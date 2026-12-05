import os
import re
import tempfile
import html
import hmac
import json
import time
import random
import asyncio
import secrets
import sqlite3
import hashlib
import threading
import smtplib
from collections import Counter
from fractions import Fraction
from email.message import EmailMessage
from decimal import Decimal
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, Request, HTTPException, Header
from fastapi.responses import FileResponse, JSONResponse

# читаем настройки из файла .env (работает и на Windows)
_env = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env):
    for _line in open(_env, encoding="utf-8"):
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ.get("OWNER_ID") or 7406050921)          # твой Telegram ID — без лимита на кручение
_rw = os.environ.get("RAILWAY_PUBLIC_DOMAIN")  # Railway подставляет адрес сам
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL")
            or (f"https://{_rw}" if _rw else "")).rstrip("/")
if not BASE_URL:
    raise RuntimeError("Не задан адрес сайта: добавьте переменную BASE_URL (https://ваш-домен)")    # https://твой-домен
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "change-me-please")
DB_PATH = os.environ.get("DB_PATH") or ("/data/bot.db" if os.path.isdir("/data") else "bot.db")  # /data = подключённый диск
DB_PERSISTENT = bool(os.environ.get("DB_PATH")) or DB_PATH.startswith("/data/")  # False -> база сотрётся при перезапуске

COOLDOWN = 12 * 60 * 60  # 12 часов
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
MENU_BTN = "🏠 Главное меню"
OLD_FEEDBACK_BTN = "✉️ Обратная связь"   # старая кнопка у прежних игроков — заменяем на меню

# ---- мини-игра «Пельмень или Тапок» (вместо орла и решки) ----
COIN_SIDES = {"pelmen": ("Пельмень", "🥟"), "tapok": ("Тапок", "🩴")}
MAX_BET = 1_000_000_000
CURRENCY = "🪙"

# ---- курс: сколько монет даём за 1 USDT (меняется переменной COINS_PER_USDT; НЕ меняйте после появления балансов) ----
COINS_PER_USDT = max(1, int(os.environ.get("COINS_PER_USDT") or 100))
DEPOSIT_NETWORK = "TRC20"   # сеть для вывода (вывод обрабатывается вручную)

# ---- приём оплаты через Crypto Pay (@CryptoBot) ----
# Токен берём ТОЛЬКО из переменной окружения CRYPTOBOT_TOKEN (Railway -> Variables), в коде его не храним.
CRYPTO_TOKEN = (os.environ.get("CRYPTOBOT_TOKEN") or "").strip()
CRYPTO_API = ("https://testnet-pay.crypt.bot/api" if os.environ.get("CRYPTOBOT_TESTNET") == "1"
              else "https://pay.crypt.bot/api")
INVOICE_TTL = 3600           # сколько секунд счёт можно оплатить
# Счёт выставляется в долларах (1 USDT = 1 USD), а платить игрок может любой из этих валют — выбирает в Crypto Bot.
CRYPTO_ASSETS = (os.environ.get("CRYPTO_ASSETS") or "USDT,TON,BTC,ETH,LTC,BNB,TRX,USDC").replace(" ", "")
MIN_DEPOSIT, MAX_DEPOSIT = COINS_PER_USDT, 1_000_000   # в монетах (минимум = 1 USDT)


def usdt_str(coins: int) -> str:
    cents = coins * 100 // COINS_PER_USDT   # округляем вниз до сотых
    return f"{cents // 100}.{cents % 100:02d}"

# ---- вейджер: бонусные монеты нужно отыграть (сумма ставок) в N раз больше бонуса, прежде чем выводить ----
WAGER_MULT = int(os.environ.get("WAGER_MULT") or 15)
WAGER_TTL = int(os.environ.get("WAGER_TTL_HOURS") or 24) * 3600   # срок на отыгрыш любого бонуса (по умолчанию 24 ч)

# ---- вывод ----
MIN_WITHDRAW = int(os.environ.get("MIN_WITHDRAW_USDT") or 5) * COINS_PER_USDT   # минимум на вывод (по умолчанию 5 USDT)
WALLET_RE = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")  # адрес TRC20

# ---- крестики-нолики и наперстки ----
TTT_BLOCK_CHANCE = 75        # % — как часто бот замечает вашу выигрышную линию и блокирует её
SHELL_MULT = (27, 10)        # выплата при угадывании: ставка x2.7 (шанс 1 из 3)
POPUP_TTL = 3 * 24 * 3600    # сколько дней непросмотренное окно ждёт игрока

# ---- Колесо фортуны ----
# Сегменты идут по часовой стрелке от верха. «Ничего» стоит дважды, на противоположных сторонах (0 и 3).
# weight — относительный шанс выпадения: меняйте веса, чтобы регулировать щедрость колеса.
WHEEL_FS_BET = 10            # ставка одного фриспина с колеса (в монетах)
FREE_MAX_WIN = 50_000        # потолок выплаты за ОДИН бесплатный спин / фрибет (в монетах)
WHEEL_PRIZES = [
    {"kind": "nothing",   "value": 0,    "name": "Ничего",        "emoji": "😢", "big": "",     "small": "НИЧЕГО",     "weight": 37, "color": "#23233a"},
    {"kind": "freebet",   "value": 1000, "name": "Фрибет 1000",   "emoji": "🎟", "big": "1000", "small": "ФРИБЕТ",     "weight": 2,  "color": "#e0a81e", "dark": True},
    {"kind": "freebet",   "value": 500,  "name": "Фрибет 500",    "emoji": "🎟", "big": "500",  "small": "ФРИБЕТ",     "weight": 6,  "color": "#b3122e"},
    {"kind": "nothing",   "value": 0,    "name": "Ничего",        "emoji": "😢", "big": "",     "small": "НИЧЕГО",     "weight": 37, "color": "#23233a"},
    {"kind": "freespins", "value": 50,   "name": "50 фриспинов",  "emoji": "💎", "big": "50",   "small": "ФРИСПИНОВ",  "weight": 3,  "color": "#6a3cff", "rare": True},
    {"kind": "freespins", "value": 30,   "name": "30 фриспинов",  "emoji": "🎰", "big": "30",   "small": "ФРИСПИНОВ",  "weight": 15, "color": "#119a68"},
]
WHEEL_EMOJI = {p["name"]: p["emoji"] for p in WHEEL_PRIZES}

# ---- реферальная программа ----
REF_MIN_USDT = 5                                   # минимальный депозит друга
REF_BONUS_USDT = int(os.environ.get("REF_BONUS_USDT") or 50)   # бонус пригласившему
REF_MIN_COINS = REF_MIN_USDT * COINS_PER_USDT
REF_BONUS_COINS = REF_BONUS_USDT * COINS_PER_USDT

# ---- промокоды ----
PROMO_MIN_BET = 10                                 # минимальная ставка фриспина (подходит ко всем слотам)
PROMO_RE = re.compile(r"^[A-Z0-9_-]{3,20}$")
BOT_USERNAME = (os.environ.get("BOT_USERNAME") or "").lstrip("@")

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db_lock = threading.Lock()
with db_lock:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS spins(user_id INTEGER, ts REAL, prize TEXT);
        CREATE TABLE IF NOT EXISTS fb_wait(user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS fb_map(owner_msg_id INTEGER PRIMARY KEY, user_id INTEGER);
        CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, first_name TEXT, username TEXT, last_seen REAL, blocked INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS balances(user_id INTEGER PRIMARY KEY, coins INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS tx(user_id INTEGER, ts REAL, delta INTEGER, reason TEXT);
        CREATE TABLE IF NOT EXISTS banned(user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS cd_skip(user_id INTEGER PRIMARY KEY, ts REAL);
        CREATE TABLE IF NOT EXISTS bj(user_id INTEGER PRIMARY KEY, deck TEXT, player TEXT, dealer TEXT, bet INTEGER);
        CREATE TABLE IF NOT EXISTS ttt(user_id INTEGER PRIMARY KEY, board TEXT, bet INTEGER);
        CREATE TABLE IF NOT EXISTS deposits(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, ts REAL, amount INTEGER, status TEXT);
        CREATE TABLE IF NOT EXISTS popups(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, icon TEXT, title TEXT, text TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS popup_seen(user_id INTEGER, popup_id INTEGER, PRIMARY KEY(user_id, popup_id));
        CREATE TABLE IF NOT EXISTS withdrawals(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, ts REAL, coins INTEGER, usdt TEXT, wallet TEXT, status TEXT, reason TEXT);
        CREATE TABLE IF NOT EXISTS admin_wait(owner_id INTEGER PRIMARY KEY, wd_id INTEGER, card_msg_id INTEGER);
        CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS luck(scope TEXT PRIMARY KEY, level INTEGER NOT NULL, until REAL);
        CREATE TABLE IF NOT EXISTS freespins(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, kind TEXT, spins_left INTEGER NOT NULL, bet INTEGER NOT NULL, source TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, coins INTEGER NOT NULL DEFAULT 0, spins INTEGER NOT NULL DEFAULT 0, bet INTEGER NOT NULL DEFAULT 0, max_uses INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, created_by INTEGER, ts REAL);
        CREATE TABLE IF NOT EXISTS promo_uses(code TEXT, user_id INTEGER, ts REAL, PRIMARY KEY(code, user_id));
        CREATE TABLE IF NOT EXISTS wager(user_id INTEGER PRIMARY KEY, left INTEGER NOT NULL DEFAULT 0, bonus INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS referrals(user_id INTEGER PRIMARY KEY, referrer_id INTEGER NOT NULL, ts REAL, rewarded INTEGER NOT NULL DEFAULT 0, reward_ts REAL);
        CREATE TABLE IF NOT EXISTS profiles(user_id INTEGER PRIMARY KEY, nickname TEXT, nick_lc TEXT, avatar TEXT, email TEXT, email_ok INTEGER NOT NULL DEFAULT 0, phone TEXT, phone_ok INTEGER NOT NULL DEFAULT 0, adult INTEGER NOT NULL DEFAULT 0, reg_ts REAL, created REAL);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_prof_nick ON profiles(nick_lc);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_prof_phone ON profiles(phone);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_prof_email ON profiles(email);
        CREATE TABLE IF NOT EXISTS email_codes(user_id INTEGER PRIMARY KEY, email TEXT NOT NULL, code_hash TEXT NOT NULL, exp REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0, sent REAL NOT NULL, cnt INTEGER NOT NULL DEFAULT 1, win REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS daily(user_id INTEGER PRIMARY KEY, streak INTEGER NOT NULL DEFAULT 0, last_day INTEGER, claims INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS vp(user_id INTEGER PRIMARY KEY, deck TEXT, hand TEXT, bet INTEGER);
        CREATE TABLE IF NOT EXISTS mines(user_id INTEGER PRIMARY KEY, bet INTEGER, mcount INTEGER, opened TEXT);
        CREATE TABLE IF NOT EXISTS twist(user_id INTEGER PRIMARY KEY, bet INTEGER NOT NULL, g INTEGER NOT NULL DEFAULT 0, o INTEGER NOT NULL DEFAULT 0, p INTEGER NOT NULL DEFAULT 0, cash INTEGER NOT NULL DEFAULT 0);
        """
    )
    try:
        db.execute("ALTER TABLE wager ADD COLUMN bonus INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE wager ADD COLUMN exp REAL")
    except sqlite3.OperationalError:
        pass
    db.execute("UPDATE wager SET exp=? WHERE left>0 AND exp IS NULL", (time.time() + WAGER_TTL,))   # уже идущим бонусам — 24 ч с момента обновления
    for _col in ("invoice_id INTEGER", "pay_url TEXT"):     # миграция: поля для счетов Crypto Pay
        try:
            db.execute(f"ALTER TABLE deposits ADD COLUMN {_col}")
        except sqlite3.OperationalError:
            pass
    db.execute("CREATE INDEX IF NOT EXISTS idx_dep_invoice ON deposits(invoice_id)")
    for _col in ("reg_ip TEXT", "reg_city TEXT"):           # миграция: IP и город игрока на момент регистрации
        try:
            db.execute(f"ALTER TABLE profiles ADD COLUMN {_col}")
        except sqlite3.OperationalError:
            pass
    db.commit()


async def tg(method: str, **data):
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{API}/{method}", json=data)
        return r.json()


async def ensure_bot_username() -> str:
    """Имя бота нужно для реферальных ссылок (t.me/<бот>?start=ref_ID)."""
    global BOT_USERNAME
    if not BOT_USERNAME:
        try:
            BOT_USERNAME = ((await tg("getMe")).get("result") or {}).get("username") or ""
        except Exception:
            pass
    return BOT_USERNAME


@asynccontextmanager
async def lifespan(app: FastAPI):
    await tg(
        "setWebhook",
        url=f"{BASE_URL}/webhook",
        secret_token=WEBHOOK_SECRET,
        allowed_updates=["message", "callback_query"],
    )
    await tg(
        "setChatMenuButton",
        menu_button={"type": "web_app", "text": "Открыть", "web_app": {"url": BASE_URL}},
    )
    if not DB_PERSISTENT:
        await tg("sendMessage", chat_id=OWNER_ID,
                 text="⚠️ База данных лежит НЕ на постоянном диске — балансы и заявки сотрутся при перезапуске.\n"
                      "Подключите в Railway Volume с путём /data и перезапустите сервис.")
    await ensure_bot_username()
    if not CRYPTO_TOKEN:
        await tg("sendMessage", chat_id=OWNER_ID,
                 text="⚠️ Не задана переменная CRYPTOBOT_TOKEN — пополнения через Crypto Bot не работают.\n"
                      "Добавьте её в Railway → Variables и перезапустите сервис.")
    if not mail_enabled():
        await tg("sendMessage", chat_id=OWNER_ID,
                 text="⚠️ Почта для регистрации не настроена — адреса почты сохраняются БЕЗ подтверждения кодом.\n"
                      "Добавьте в Railway → Variables: RESEND_API_KEY и EMAIL_FROM (или SMTP_HOST, SMTP_USER, SMTP_PASS, EMAIL_FROM) и перезапустите сервис.")
    poller = asyncio.create_task(deposit_poller())
    sweeper = asyncio.create_task(wager_sweeper())
    yield
    poller.cancel()
    sweeper.cancel()


async def wager_sweeper():
    """Раз в минуту сжигает бонусы, которые не отыграли за срок, и уведомляет игроков."""
    while True:
        await asyncio.sleep(60)
        try:
            with db_lock:
                gone = wager_expire_nolock()
            for u, removed in gone:
                msg = (f"⌛ Время на отыгрыш бонуса вышло ({WAGER_TTL // 3600} ч). "
                       + (f"Бонусные {removed} {CURRENCY} сгорели." if removed else "Вейджер сброшен."))
                try:
                    await tg("sendMessage", chat_id=u, text=msg)
                except Exception:
                    pass
        except Exception as e:
            print("wager_sweeper error:", e)


app = FastAPI(lifespan=lifespan)


# ---------- IP и город игрока ----------
_ip_cache: dict = {}          # user_id -> последний IP, с которого игрок открывал приложение


def client_ip(req: Request) -> str:
    """Реальный IP клиента (за прокси Railway он приходит в заголовках)."""
    h = req.headers
    ip = (h.get("x-real-ip") or (h.get("x-forwarded-for") or "").split(",")[0] or (req.client.host if req.client else "")).strip()
    return ip[:64]


def note_ip(uid: int, req: Request):
    ip = client_ip(req)
    if ip:
        _ip_cache[uid] = ip


def _is_public_ip(ip: str) -> bool:
    try:
        import ipaddress
        a = ipaddress.ip_address(ip)
        return not (a.is_private or a.is_loopback or a.is_reserved or a.is_link_local or a.is_multicast)
    except ValueError:
        return False


async def geo_city(ip: str) -> str:
    """Город по IP (бесплатные сервисы, по очереди). Пустая строка, если определить не удалось."""
    if not _is_public_ip(ip):
        return ""
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            try:
                d = (await c.get(f"https://ipwho.is/{ip}", params={"lang": "ru", "fields": "success,city,country"})).json()
                if d.get("success"):
                    return ", ".join(x for x in (d.get("city"), d.get("country")) if x)
            except Exception as e:
                print("geo ipwho.is:", repr(e))
            d = (await c.get(f"http://ip-api.com/json/{ip}", params={"lang": "ru", "fields": "status,city,country"})).json()
            if d.get("status") == "success":
                return ", ".join(x for x in (d.get("city"), d.get("country")) if x)
    except Exception as e:
        print("geo ip-api:", repr(e))
    return ""


async def geo_fill(uid: int, ip: str):
    """Фоном определяем город и дописываем его в профиль."""
    city = await geo_city(ip)
    if city:
        with db_lock:
            db.execute("UPDATE profiles SET reg_city=? WHERE user_id=?", (city, uid))
            db.commit()


# ---------- проверка initData от Telegram ----------
def check_init_data(init_data: str) -> dict:
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    their_hash = pairs.pop("hash", None)
    if not their_hash:
        raise HTTPException(401, "no hash")
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    mine = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(mine, their_hash):
        raise HTTPException(401, "bad hash")
    if time.time() - int(pairs.get("auth_date", 0)) > 86400:
        raise HTTPException(401, "expired")
    return json.loads(pairs["user"])


def _cd_nolock(uid: int) -> int:
    if uid == OWNER_ID:
        return 0
    last = db.execute("SELECT MAX(ts) FROM spins WHERE user_id=?", (uid,)).fetchone()[0]
    if not last:
        return 0
    skip = db.execute("SELECT ts FROM cd_skip WHERE user_id=?", (uid,)).fetchone()
    if skip and skip[0] >= last:  # админ сбросил кулдаун после последней прокрутки
        return 0
    return max(0, int(COOLDOWN - (time.time() - last)))


def seconds_left(uid: int) -> int:
    with db_lock:
        return _cd_nolock(uid)


# ---------- пользователи и баланс ----------
def touch_user(u: dict):
    with db_lock:
        db.execute(
            "INSERT INTO users(user_id, first_name, username, last_seen, blocked) VALUES(?,?,?,?,0) "
            "ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name, "
            "username=excluded.username, last_seen=excluded.last_seen, blocked=0",
            (u["id"], u.get("first_name", ""), (u.get("username") or "").lower(), time.time()),
        )
        db.commit()


def get_balance(uid: int) -> int:
    row = db.execute("SELECT coins FROM balances WHERE user_id=?", (uid,)).fetchone()
    return row[0] if row else 0


def add_balance(uid: int, delta: int, reason: str) -> int:
    """Вызывать только под db_lock. Возвращает новый баланс."""
    db.execute("INSERT OR IGNORE INTO balances(user_id, coins) VALUES(?,0)", (uid,))
    db.execute("UPDATE balances SET coins = coins + ? WHERE user_id=?", (delta, uid))
    db.execute("INSERT INTO tx VALUES(?,?,?,?)", (uid, time.time(), delta, reason))
    if delta > 0 and (reason.startswith(("referral bonus", "promo ", "free "))):   # бонусные начисления -> вейджер
        db.execute("INSERT INTO wager(user_id, left, bonus, exp) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                   "left=left+excluded.left, bonus=bonus+excluded.bonus, exp=excluded.exp",
                   (uid, delta * WAGER_MULT, delta, time.time() + WAGER_TTL))   # каждое новое начисление даёт 24 ч на весь отыгрыш
    db.commit()
    return get_balance(uid)


def wager_play(uid: int, bet: int):
    """Реальная ставка (не фриспин) засчитывается в отыгрыш. Вызывать под db_lock."""
    db.execute("UPDATE wager SET left=MAX(0, left-?) WHERE user_id=? AND left>0 AND (exp IS NULL OR exp>?)", (bet, uid, time.time()))
    db.execute("UPDATE wager SET bonus=0 WHERE user_id=? AND left=0 AND bonus>0", (uid,))   # отыграли — бонус стал обычными деньгами


def wager_expire_nolock(uid=None) -> list:
    """Сгоревшие бонусы (не отыграли за WAGER_TTL): бонусные монеты списываются, вейджер обнуляется.
    Вызывать под db_lock. Возвращает [(user_id, списано_монет)]."""
    q, args = "SELECT user_id, bonus FROM wager WHERE left>0 AND exp IS NOT NULL AND exp<=?", [time.time()]
    if uid is not None:
        q += " AND user_id=?"
        args.append(uid)
    out = []
    for u, bonus in db.execute(q, args).fetchall():
        removed = min(bonus, get_balance(u))
        if removed > 0:
            add_balance(u, -removed, "bonus expired")
        db.execute("UPDATE wager SET left=0, bonus=0, exp=NULL WHERE user_id=?", (u,))
        out.append((u, removed))
    if out:
        db.commit()
    return out


def wager_left(uid: int) -> int:
    """Вызывать под db_lock."""
    wager_expire_nolock(uid)
    row = db.execute("SELECT left FROM wager WHERE user_id=?", (uid,)).fetchone()
    return row[0] if row else 0


def wager_ends_in(uid: int) -> int:
    """Сколько секунд осталось на отыгрыш (0 — бонуса нет). Вызывать под db_lock."""
    row = db.execute("SELECT exp FROM wager WHERE user_id=? AND left>0", (uid,)).fetchone()
    return max(0, int(row[0] - time.time())) if row and row[0] else 0


def resolve_target(target: str):
    """Вызывать под db_lock. ID или @username -> (user_id, first_name, username) или None."""
    t = str(target).strip()
    if not t:
        return None
    if t.lstrip("-").isdigit():
        return db.execute("SELECT user_id, first_name, username FROM users WHERE user_id=?", (int(t),)).fetchone()
    return db.execute(
        "SELECT user_id, first_name, username FROM users WHERE username=?", (t.lstrip("@").lower(),)
    ).fetchone()


def is_banned(uid: int) -> bool:
    return db.execute("SELECT 1 FROM banned WHERE user_id=?", (uid,)).fetchone() is not None


def is_admin(uid: int) -> bool:
    """Вызывать под db_lock."""
    return uid == OWNER_ID or db.execute("SELECT 1 FROM admins WHERE user_id=?", (uid,)).fetchone() is not None


# ---------- регулятор удачи («щедрый режим») ----------
# Уровень задаёт, сколько раз игра «бросает кубик» и отдаёт игроку лучший исход.
# 0 — обычные шансы, 1 — лучший из 2 попыток, 2 — лучший из 3. Режим только повышает шансы игрока.
LUCK_NAMES = ["Обычная", "Щедрая (×2)", "Очень щедрая (×3)"]
LUCK_TRIES = [1, 2, 3]


def luck_tries(uid: int) -> int:
    """Сколько попыток получит игрок. Вызывать под db_lock."""
    rows = db.execute(
        "SELECT level FROM luck WHERE scope IN ('global', ?) AND (until IS NULL OR until>?)",
        (f"u:{uid}", time.time()),
    ).fetchall()
    lvl = max([r[0] for r in rows] + [0])
    return LUCK_TRIES[max(0, min(lvl, len(LUCK_TRIES) - 1))]


BANNED_RESP = lambda: JSONResponse({"error": "banned"}, status_code=403)


def reg_block(uid: int):
    """Проверка регистрации. Вызывать под db_lock. None — можно, иначе готовый ответ 403 not_registered.
    Владелец (OWNER_ID) освобождён, чтобы можно было тестировать."""
    if uid == OWNER_ID:
        return None
    if reg_done(reg_refresh(uid)):
        return None
    return JSONResponse({"error": "not_registered"}, status_code=403)


async def body_user(req: Request):
    body = await req.json()
    user = check_init_data(body["initData"])
    note_ip(user["id"], req)
    return body, user


async def body_admin(req: Request):
    body, user = await body_user(req)
    with db_lock:
        ok = is_admin(user["id"])
    if not ok:  # проверка на сервере, а не в интерфейсе
        raise HTTPException(403, "admin only")
    return body, user

# ---------- API для мини-приложения ----------
@app.get("/")
async def index():
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"),
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})   # чтобы Telegram не держал старую версию


# ---------- фриспины и фрибеты ----------
def packs_nolock(uid: int) -> list:
    """Бесплатные вращения игрока. Вызывать под db_lock."""
    rows = db.execute(
        "SELECT id, kind, spins_left, bet FROM freespins WHERE user_id=? AND spins_left>0 ORDER BY kind DESC, bet, id",
        (uid,),
    ).fetchall()
    return [{"id": a, "kind": k, "left": n, "bet": b} for a, k, n, b in rows]


def grant_pack(uid: int, kind: str, n: int, bet: int, source: str):
    """kind: 'freespins' | 'freebet'. Одинаковые наборы складываются. Вызывать под db_lock."""
    cur = db.execute(
        "UPDATE freespins SET spins_left=spins_left+? WHERE user_id=? AND kind=? AND bet=? AND spins_left>0",
        (n, uid, kind, bet),
    )
    if cur.rowcount == 0:
        db.execute("INSERT INTO freespins(user_id, kind, spins_left, bet, source, ts) VALUES(?,?,?,?,?,?)",
                   (uid, kind, n, bet, source, time.time()))
    db.commit()


@app.post("/api/status")
async def status(req: Request):
    user = check_init_data((await req.json())["initData"])
    note_ip(user["id"], req)
    touch_user(user)
    with db_lock:
        bal = get_balance(user["id"])
        adm = is_admin(user["id"])
        packs = packs_nolock(user["id"])
        wl = wager_left(user["id"])
        bal = get_balance(user["id"])            # после возможного сгорания бонуса
    return {
        "balance": bal,
        "is_admin": adm,
        "is_owner": user["id"] == OWNER_ID,
        "left": seconds_left(user["id"]),
        "packs": packs,
        "wager_left": wl, "rate": COINS_PER_USDT, "min_deposit": MIN_DEPOSIT, "min_withdraw": MIN_WITHDRAW,
        "ref_bonus_usdt": REF_BONUS_USDT, "ref_min_usdt": REF_MIN_USDT,
        "prizes": [{k: p.get(k) for k in ("kind", "name", "emoji", "big", "small", "color", "dark", "rare")}
                   for p in WHEEL_PRIZES],
    }


@app.post("/api/history")
async def history(req: Request):
    user = check_init_data((await req.json())["initData"])
    with db_lock:
        rows = db.execute(
            "SELECT prize, ts FROM spins WHERE user_id=? ORDER BY ts DESC LIMIT 50", (user["id"],)
        ).fetchall()
    return {"items": [{"prize": p, "ts": t, "emoji": WHEEL_EMOJI.get(p, "🎁")} for p, t in rows]}


@app.post("/api/spin")
async def spin(req: Request):
    user = check_init_data((await req.json())["initData"])
    uid = user["id"]
    with db_lock:  # защита от двойного нажатия
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        left = seconds_left_nolock(uid)
        if left > 0:
            return JSONResponse({"error": "cooldown", "left": left}, status_code=429)
        idx = random.SystemRandom().choices(range(len(WHEEL_PRIZES)), weights=[p["weight"] for p in WHEEL_PRIZES])[0]
        p = WHEEL_PRIZES[idx]
        db.execute("INSERT INTO spins VALUES(?,?,?)", (uid, time.time(), p["name"]))
        if p["kind"] == "freebet":
            grant_pack(uid, "freebet", 1, p["value"], "wheel")
        elif p["kind"] == "freespins":
            grant_pack(uid, "freespins", p["value"], WHEEL_FS_BET, "wheel")
        db.commit()
        packs = packs_nolock(uid)
    if p["kind"] == "freebet":
        text = f"🎟 Фрибет {p['value']} {CURRENCY}! Используйте его в слотах — выигрыш ваш"
    elif p["kind"] == "freespins":
        text = f"{p['emoji']} {p['value']} фриспинов по {WHEEL_FS_BET} {CURRENCY}! Крутите их в слотах"
    else:
        text = "😢 В этот раз ничего — повезёт в другой раз"
    await tg("sendMessage", chat_id=uid, text=f"🎡 Колесо фортуны: {text}" if p["kind"] != "nothing" else f"🎡 {text}")
    return {"index": idx, "name": p["name"], "kind": p["kind"], "text": text, "packs": packs,
            "left": 0 if uid == OWNER_ID else COOLDOWN}


seconds_left_nolock = _cd_nolock


# ---------- мини-игры ----------
@app.post("/api/coin")
async def coin(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    side = body.get("side")
    try:
        bet = int(body.get("bet"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    if side not in COIN_SIDES or bet < 1 or bet > MAX_BET:
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:  # атомарно: проверка баланса + списание/начисление
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        bal = get_balance(uid)
        if bet > bal:
            return JSONResponse({"error": "no_money", "balance": bal}, status_code=400)
        for _ in range(luck_tries(uid)):          # режим удачи: даём несколько попыток, берём выигрышную
            result = secrets.choice(list(COIN_SIDES))
            if result == side:
                break
        won = result == side
        wager_play(uid, bet)
        bal = add_balance(uid, bet if won else -bet, f"coin {'win' if won else 'lose'}")
    return {"result": result, "won": won, "balance": bal}


# ---------- админка (только OWNER_ID) ----------
@app.post("/api/admin/stats")
async def admin_stats(req: Request):
    await body_admin(req)
    with db_lock:
        users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        blocked = db.execute("SELECT COUNT(*) FROM users WHERE blocked=1").fetchone()[0]
        total = db.execute("SELECT COALESCE(SUM(coins),0) FROM balances").fetchone()[0]
        top = db.execute(
            "SELECT b.user_id, u.first_name, u.username, b.coins FROM balances b "
            "LEFT JOIN users u ON u.user_id=b.user_id WHERE b.coins<>0 ORDER BY b.coins DESC LIMIT 10"
        ).fetchall()
    return {
        "users": users, "blocked": blocked, "total": total, "persistent": DB_PERSISTENT,
        "top": [{"id": i, "name": n or "", "username": un or "", "coins": c} for i, n, un, c in top],
    }


@app.post("/api/admin/give")
async def admin_give(req: Request):
    body, _ = await body_admin(req)
    target = str(body.get("target", "")).strip()
    try:
        amount = int(body.get("amount"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "Некорректная сумма"}, status_code=400)
    if amount == 0 or abs(amount) > MAX_BET:
        return JSONResponse({"error": "Некорректная сумма"}, status_code=400)
    with db_lock:
        row = resolve_target(target)
        if not row:
            return JSONResponse(
                {"error": "Пользователь не найден (он должен хотя бы раз открыть бота)"}, status_code=404
            )
        uid, name = row[0], row[1]
        if amount < 0 and get_balance(uid) + amount < 0:
            amount = -get_balance(uid)  # не уходим в минус
            if amount == 0:
                return JSONResponse({"error": "У пользователя уже 0"}, status_code=400)
        new_bal = add_balance(uid, amount, "admin")
    if amount > 0:
        await tg("sendMessage", chat_id=uid, text=f"💰 Вам начислено {amount} {CURRENCY}\nБаланс: {new_bal} {CURRENCY}")
    return {"ok": True, "user_id": uid, "name": name, "balance": new_bal, "applied": amount}


_broadcast_running = False


async def run_broadcast(text: str):
    global _broadcast_running
    ok = fail = 0
    try:
        with db_lock:
            ids = [r[0] for r in db.execute("SELECT user_id FROM users WHERE blocked=0").fetchall()]
        async with httpx.AsyncClient(timeout=15) as c:
            for uid in ids:
                try:
                    r = (await c.post(f"{API}/sendMessage", json={"chat_id": uid, "text": text})).json()
                except Exception:
                    r = {"ok": False}
                if r.get("ok"):
                    ok += 1
                else:
                    fail += 1
                    if r.get("error_code") == 403:  # пользователь заблокировал бота
                        with db_lock:
                            db.execute("UPDATE users SET blocked=1 WHERE user_id=?", (uid,))
                            db.commit()
                    elif r.get("error_code") == 429:
                        await asyncio.sleep(r.get("parameters", {}).get("retry_after", 3))
                await asyncio.sleep(0.05)  # ~20 сообщений/сек, в рамках лимитов Telegram
        await tg("sendMessage", chat_id=OWNER_ID, text=f"📣 Рассылка завершена\n✅ Доставлено: {ok}\n❌ Не доставлено: {fail}")
    finally:
        _broadcast_running = False


@app.post("/api/admin/broadcast")
async def admin_broadcast(req: Request):
    global _broadcast_running
    body, _ = await body_admin(req)
    text = str(body.get("text", "")).strip()
    if not text or len(text) > 4000:
        return JSONResponse({"error": "Текст пустой или длиннее 4000 символов"}, status_code=400)
    if _broadcast_running:
        return JSONResponse({"error": "Предыдущая рассылка ещё идёт"}, status_code=409)
    with db_lock:
        n = db.execute("SELECT COUNT(*) FROM users WHERE blocked=0").fetchone()[0]
    _broadcast_running = True
    asyncio.create_task(run_broadcast(text))
    return {"ok": True, "recipients": n}


# ---------- Игра «21» (Очко) ----------
SUITS = "♠♥♦♣"
RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]


def card_val(c: str) -> int:
    r = c[:-1]
    # 2–10 по номиналу, валет 2, дама 3, король 4, туз 11 (или 1 при переборе)
    return 11 if r == "A" else {"J": 2, "Q": 3, "K": 4}.get(r) or int(r)


def is_golden(cards) -> bool:
    """Золотое очко: два туза на первой раздаче — мгновенная победа."""
    return len(cards) == 2 and all(c[:-1] == "A" for c in cards)


def hand_value(cards) -> int:
    total = sum(card_val(c) for c in cards)
    aces = sum(1 for c in cards if c[:-1] == "A")
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


def bj_load(uid: int):
    row = db.execute("SELECT deck, player, dealer, bet FROM bj WHERE user_id=?", (uid,)).fetchone()
    if not row:
        return None
    return {"deck": json.loads(row[0]), "player": json.loads(row[1]), "dealer": json.loads(row[2]), "bet": row[3]}


def bj_save(uid: int, g: dict):
    db.execute(
        "INSERT OR REPLACE INTO bj VALUES(?,?,?,?,?)",
        (uid, json.dumps(g["deck"]), json.dumps(g["player"]), json.dumps(g["dealer"]), g["bet"]),
    )
    db.commit()


def bj_view(uid: int, g: dict, outcome=None, payout=0) -> dict:
    finished = outcome is not None
    dealer = g["dealer"] if finished else [g["dealer"][0], "??"]
    bal = get_balance(uid)
    return {
        "active": not finished,
        "player": g["player"], "player_value": hand_value(g["player"]),
        "dealer": dealer, "dealer_value": hand_value(g["dealer"]) if finished else hand_value(g["dealer"][:1]),
        "bet": g["bet"], "outcome": outcome, "payout": payout, "balance": bal,
        "can_double": (not finished) and len(g["player"]) == 2 and bal >= g["bet"],
    }


def bj_settle(uid: int, g: dict, outcome: str) -> dict:
    bet = g["bet"]
    payout = {"golden": bet + bet * 3 // 2, "win": bet * 2, "push": bet, "lose": 0}[outcome]
    if payout:
        add_balance(uid, payout, f"bj {outcome}")
    db.execute("DELETE FROM bj WHERE user_id=?", (uid,))
    db.commit()
    return bj_view(uid, g, outcome, payout)


def bj_stand(uid: int, g: dict) -> dict:
    while hand_value(g["dealer"]) < 17:  # дилер берёт до 17
        g["dealer"].append(g["deck"].pop())
    pv, dv = hand_value(g["player"]), hand_value(g["dealer"])
    outcome = "win" if dv > 21 or pv > dv else "push" if pv == dv else "lose"
    return bj_settle(uid, g, outcome)


@app.post("/api/bj/state")
async def bj_state(req: Request):
    _, user = await body_user(req)
    with db_lock:
        g = bj_load(user["id"])
        return bj_view(user["id"], g) if g else {"active": False, "balance": get_balance(user["id"])}


@app.post("/api/bj/start")
async def bj_start(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        bet = int(body.get("bet"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    if bet < 1 or bet > MAX_BET:
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        if bj_load(uid):
            return JSONResponse({"error": "already_active"}, status_code=409)
        bal = get_balance(uid)
        if bet > bal:
            return JSONResponse({"error": "no_money", "balance": bal}, status_code=400)
        wager_play(uid, bet)
        add_balance(uid, -bet, "bj bet")
        deck = [r + s_ for r in RANKS for s_ in SUITS]
        secrets.SystemRandom().shuffle(deck)
        g = {"deck": deck, "player": [deck.pop(), deck.pop()], "dealer": [], "bet": bet}
        g["dealer"] = [g["deck"].pop(), g["deck"].pop()]
        p_gold, d_gold = is_golden(g["player"]), is_golden(g["dealer"])
        if p_gold and d_gold:
            return bj_settle(uid, g, "push")
        if p_gold:
            return bj_settle(uid, g, "golden")  # золотое очко — мгновенная победа
        if d_gold:
            return bj_settle(uid, g, "lose")
        bj_save(uid, g)
        return bj_view(uid, g)


@app.post("/api/bj/action")
async def bj_action(req: Request):
    body, user = await body_user(req)
    uid, act = user["id"], body.get("action")
    with db_lock:
        g = bj_load(uid)
        if not g:
            return JSONResponse({"error": "no_game"}, status_code=409)
        if act == "hit":
            g["player"].append(g["deck"].pop())
            v = hand_value(g["player"])
            if v > 21:
                return bj_settle(uid, g, "lose")
            if v == 21:
                return bj_stand(uid, g)
            bj_save(uid, g)
            return bj_view(uid, g)
        if act == "stand":
            return bj_stand(uid, g)
        if act == "double":
            if len(g["player"]) != 2 or get_balance(uid) < g["bet"]:
                return JSONResponse({"error": "cant_double"}, status_code=400)
            wager_play(uid, g["bet"])
            add_balance(uid, -g["bet"], "bj double")
            g["bet"] *= 2
            g["player"].append(g["deck"].pop())
            if hand_value(g["player"]) > 21:
                return bj_settle(uid, g, "lose")
            return bj_stand(uid, g)
        return JSONResponse({"error": "bad_action"}, status_code=400)


# ---------- ещё функции админа ----------
@app.post("/api/admin/find")
async def admin_find(req: Request):
    body, _ = await body_admin(req)
    with db_lock:
        row = resolve_target(body.get("target", ""))
        if not row:
            return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
        uid = row[0]
        info = db.execute("SELECT last_seen, blocked FROM users WHERE user_id=?", (uid,)).fetchone()
        spins = db.execute("SELECT COUNT(*) FROM spins WHERE user_id=?", (uid,)).fetchone()[0]
        return {
            "id": uid, "name": row[1], "username": row[2], "balance": get_balance(uid),
            "last_seen": info[0], "blocked_bot": bool(info[1]), "banned": is_banned(uid),
            "spins": spins, "cooldown_left": _cd_nolock(uid),
            "nick": prof_get(uid, create=False)["nickname"] or "",
            "phone": prof_get(uid, create=False)["phone"] or "", "email": prof_get(uid, create=False)["email"] or "",
            "registered": reg_done(prof_get(uid, create=False)),
        }


@app.post("/api/admin/setbal")
async def admin_setbal(req: Request):
    body, _ = await body_admin(req)
    try:
        amount = int(body.get("amount"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "Некорректная сумма"}, status_code=400)
    if amount < 0 or amount > MAX_BET:
        return JSONResponse({"error": "Сумма от 0 до 1 000 000 000"}, status_code=400)
    with db_lock:
        row = resolve_target(body.get("target", ""))
        if not row:
            return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
        delta = amount - get_balance(row[0])
        bal = add_balance(row[0], delta, "admin set") if delta else amount
    return {"ok": True, "name": row[1], "balance": bal}


@app.post("/api/admin/giveall")
async def admin_giveall(req: Request):
    global _broadcast_running
    body, _ = await body_admin(req)
    try:
        amount = int(body.get("amount"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "Некорректная сумма"}, status_code=400)
    notify = bool(body.get("notify"))
    if amount < 1 or amount > MAX_BET:
        return JSONResponse({"error": "Сумма от 1 до 1 000 000 000"}, status_code=400)
    if notify and _broadcast_running:
        return JSONResponse({"error": "Сейчас идёт рассылка, подождите"}, status_code=409)
    with db_lock:
        ids = [r[0] for r in db.execute("SELECT user_id FROM users").fetchall()]
        for uid in ids:
            add_balance(uid, amount, "admin give all")
    if notify:
        _broadcast_running = True
        asyncio.create_task(run_broadcast(f"🎁 Всем игрокам начислено {amount} {CURRENCY}! Заходите играть."))
    return {"ok": True, "count": len(ids)}


@app.post("/api/admin/resetcd")
async def admin_resetcd(req: Request):
    body, _ = await body_admin(req)
    with db_lock:
        row = resolve_target(body.get("target", ""))
        if not row:
            return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
        db.execute("INSERT OR REPLACE INTO cd_skip VALUES(?,?)", (row[0], time.time()))
        db.commit()
    return {"ok": True, "name": row[1]}


@app.post("/api/admin/ban")
async def admin_ban(req: Request):
    body, _ = await body_admin(req)
    ban = bool(body.get("ban"))
    with db_lock:
        row = resolve_target(body.get("target", ""))
        if not row:
            return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
        if is_admin(row[0]):
            return JSONResponse({"error": "Админов банить нельзя 🙂"}, status_code=400)
        if ban:
            db.execute("INSERT OR IGNORE INTO banned VALUES(?)", (row[0],))
        else:
            db.execute("DELETE FROM banned WHERE user_id=?", (row[0],))
        db.commit()
    return {"ok": True, "name": row[1], "banned": ban}


@app.post("/api/admin/dm")
async def admin_dm(req: Request):
    body, _ = await body_admin(req)
    text = str(body.get("text", "")).strip()
    if not text or len(text) > 4000:
        return JSONResponse({"error": "Текст пустой или длиннее 4000 символов"}, status_code=400)
    with db_lock:
        row = resolve_target(body.get("target", ""))
    if not row:
        return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
    r = await tg("sendMessage", chat_id=row[0], text=f"💬 Сообщение от администратора:\n\n{text}")
    if not r.get("ok"):
        return JSONResponse({"error": "Не доставлено (возможно, пользователь заблокировал бота)"}, status_code=502)
    return {"ok": True, "name": row[1]}


@app.post("/api/admin/log")
async def admin_log(req: Request):
    await body_admin(req)
    with db_lock:
        rows = db.execute(
            "SELECT t.ts, t.user_id, u.first_name, u.username, t.delta, t.reason FROM tx t "
            "LEFT JOIN users u ON u.user_id=t.user_id ORDER BY t.ts DESC LIMIT 25"
        ).fetchall()
    return {"items": [{"ts": a, "id": b, "name": c or "", "username": d or "", "delta": e, "reason": f}
                      for a, b, c, d, e, f in rows]}


_IMAGES = {
    "clover.svg": "image/svg+xml", "ace.svg": "image/svg+xml", "money.svg": "image/svg+xml", "sad.svg": "image/svg+xml",
    "pug.png": "image/png", "beag.png": "image/png", "rott.png": "image/png", "lep.png": "image/png",
    "bonus.jpg": "image/jpeg",
}


@app.get("/static/{name}")
async def static_img(name: str):
    if name not in _IMAGES:
        raise HTTPException(404)
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), media_type=_IMAGES[name],
                        headers={"Cache-Control": "public, max-age=86400"})


# ---------- Крестики-нолики ----------
WIN_LINES = [(0, 1, 2), (3, 4, 5), (6, 7, 8), (0, 3, 6), (1, 4, 7), (2, 5, 8), (0, 4, 8), (2, 4, 6)]


def ttt_winner(b: str):
    for a, c, d in WIN_LINES:
        if b[a] != "-" and b[a] == b[c] == b[d]:
            return b[a]
    return None


def ttt_bot_move(b: str) -> int:
    empty = [i for i, ch in enumerate(b) if ch == "-"]
    for mark, chance in (("O", 100), ("X", TTT_BLOCK_CHANCE)):  # сначала выиграть, потом (не всегда) заблокировать
        if secrets.randbelow(100) < chance:
            for i in empty:
                if ttt_winner(b[:i] + mark + b[i + 1:]) == mark:
                    return i
    if 4 in empty and secrets.randbelow(100) < 70:
        return 4
    return secrets.choice(empty)


def ttt_view(uid: int, b: str, bet: int, outcome=None, payout=0) -> dict:
    return {"active": outcome is None, "board": list(b), "bet": bet, "outcome": outcome,
            "payout": payout, "balance": get_balance(uid)}


def ttt_settle(uid: int, b: str, bet: int, outcome: str) -> dict:
    payout = {"win": bet * 2, "push": bet, "lose": 0}[outcome]
    if payout:
        add_balance(uid, payout, f"ttt {outcome}")
    db.execute("DELETE FROM ttt WHERE user_id=?", (uid,))
    db.commit()
    return ttt_view(uid, b, bet, outcome, payout)


@app.post("/api/ttt/state")
async def ttt_state(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        row = db.execute("SELECT board, bet FROM ttt WHERE user_id=?", (uid,)).fetchone()
        return ttt_view(uid, row[0], row[1]) if row else {"active": False, "balance": get_balance(uid)}


@app.post("/api/ttt/start")
async def ttt_start(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        bet = int(body.get("bet"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    if bet < 1 or bet > MAX_BET:
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        if db.execute("SELECT 1 FROM ttt WHERE user_id=?", (uid,)).fetchone():
            return JSONResponse({"error": "already_active"}, status_code=409)
        bal = get_balance(uid)
        if bet > bal:
            return JSONResponse({"error": "no_money", "balance": bal}, status_code=400)
        wager_play(uid, bet)
        add_balance(uid, -bet, "ttt bet")
        b = "-" * 9
        db.execute("INSERT OR REPLACE INTO ttt VALUES(?,?,?)", (uid, b, bet))
        db.commit()
        return ttt_view(uid, b, bet)


@app.post("/api/ttt/move")
async def ttt_move(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        cell = int(body.get("cell"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_cell"}, status_code=400)
    if not 0 <= cell <= 8:
        return JSONResponse({"error": "bad_cell"}, status_code=400)
    with db_lock:
        row = db.execute("SELECT board, bet FROM ttt WHERE user_id=?", (uid,)).fetchone()
        if not row:
            return JSONResponse({"error": "no_game"}, status_code=409)
        b, bet = row
        if b[cell] != "-":
            return JSONResponse({"error": "bad_cell"}, status_code=400)
        b = b[:cell] + "X" + b[cell + 1:]          # ход игрока
        if ttt_winner(b) == "X":
            return ttt_settle(uid, b, bet, "win")
        if "-" not in b:
            return ttt_settle(uid, b, bet, "push")
        j = ttt_bot_move(b)                         # ход бота
        b = b[:j] + "O" + b[j + 1:]
        if ttt_winner(b) == "O":
            return ttt_settle(uid, b, bet, "lose")
        if "-" not in b:
            return ttt_settle(uid, b, bet, "push")
        db.execute("UPDATE ttt SET board=? WHERE user_id=?", (b, uid))
        db.commit()
        return ttt_view(uid, b, bet)


# ---------- Наперстки ----------
@app.post("/api/shell")
async def shell(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        bet, cup = int(body.get("bet")), int(body.get("cup"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    if bet < 1 or bet > MAX_BET or cup not in (0, 1, 2):
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        bal = get_balance(uid)
        if bet > bal:
            return JSONResponse({"error": "no_money", "balance": bal}, status_code=400)
        for _ in range(luck_tries(uid)):            # режим удачи: несколько попыток, берём угаданную
            ball = secrets.randbelow(3)
            if ball == cup:
                break
        won = ball == cup
        payout = bet * SHELL_MULT[0] // SHELL_MULT[1] if won else 0
        wager_play(uid, bet)
        bal = add_balance(uid, payout - bet, f"shell {'win' if won else 'lose'}")
    return {"ball": ball, "won": won, "payout": payout, "balance": bal}


# ---------- Слоты ----------
def _strip(counts: dict, seed: int) -> list:
    """Лента барабана: символы в фиксированном (перемешанном) порядке."""
    s = [k for k, n in counts.items() for _ in range(n)]
    random.Random(seed).shuffle(s)
    return s


# pay[символ] = {сколько_подряд_слева: выплата в «ставках на линию»}
# Общая ставка делится поровну между линиями: выплата = ставка * сумма_выплат / число_линий
SLOTS = {
    # 1) классика 3 барабана × 3 ряда, 5 линий (3 горизонтали + 2 диагонали)
    "fruit": {
        "name": "Фруктовый", "emoji": "🍒", "reels": 3, "rows": 3,
        "lines": [[0, 0, 0], [1, 1, 1], [2, 2, 2], [0, 1, 2], [2, 1, 0]],
        "strip": _strip({"🍒": 7, "🍋": 6, "🍉": 4, "🔔": 3, "⭐": 2, "7️⃣": 1}, 11),
        "wild": None,
        "pay": {"🍒": {3: 11}, "🍋": {3: 15}, "🍉": {3: 25}, "🔔": {3: 48}, "⭐": {3: 115}, "7️⃣": {3: 375}},
        "info": "3 барабана × 3 ряда, 5 линий: 3 горизонтали и 2 диагонали. Три одинаковых на линии — выигрыш.",
    },
    # 2) 5 барабанов × 3 ряда, 10 линий, дикий символ, выигрыш от 3 слева направо
    "pelmen": {
        "name": "Пельмень-Мания", "emoji": "🥟", "reels": 5, "rows": 3,
        "lines": [[1, 1, 1, 1, 1], [0, 0, 0, 0, 0], [2, 2, 2, 2, 2], [0, 1, 2, 1, 0], [2, 1, 0, 1, 2],
                  [0, 0, 1, 2, 2], [2, 2, 1, 0, 0], [1, 0, 0, 0, 1], [1, 2, 2, 2, 1], [0, 1, 1, 1, 0]],
        "strip": _strip({"🧅": 8, "🥔": 8, "🍅": 6, "🧄": 5, "🩴": 3, "🥟": 2}, 22),
        "wild": "🥟",
        "pay": {"🧅": {3: 4, 4: 10, 5: 30}, "🥔": {3: 4, 4: 10, 5: 30}, "🍅": {3: 6, 4: 15, 5: 50},
                "🧄": {3: 10, 4: 30, 5: 100}, "🩴": {3: 20, 4: 80, 5: 300}, "🥟": {3: 40, 4: 160, 5: 800}},
        "info": "5 барабанов × 3 ряда, 10 линий. Комбинация считается слева направо от 3 одинаковых. 🥟 — дикий, заменяет любой символ.",
    },
    # 3) старый добрый «одноручный бандит»: 3 барабана × 1 ряд, 1 линия
    "classic": {
        "name": "Классика 777", "emoji": "7️⃣", "reels": 3, "rows": 1,
        "lines": [[0, 0, 0]],
        "strip": _strip({"🍒": 7, "🍋": 6, "🔔": 4, "💎": 3, "7️⃣": 2}, 33),
        "wild": None,
        "pay": {"🍒": {2: 2, 3: 8}, "🍋": {3: 9}, "🔔": {3: 17}, "💎": {3: 44}, "7️⃣": {3: 195}},
        "info": "3 барабана, 1 линия. Две 🍒 слева — уже выигрыш, три 7️⃣ — джекпот x195!",
    },
}


def slot_line_pay(cfg: dict, syms: list):
    """Лучшая выплата по одной линии -> (выплата, сколько символов, символ) или None."""
    wild, pay = cfg.get("wild"), cfg["pay"]
    base = next((s for s in syms if s != wild), None)
    best = None
    for target in {t for t in (base, wild) if t}:
        n = 0
        for s in syms:
            if s == target or (wild and s == wild):
                n += 1
            else:
                break
        table = pay.get(target, {})
        ks = [k for k in table if k <= n]
        p = table[max(ks)] if ks else 0
        if p and (best is None or p > best[0]):
            best = (p, n, target)
    return best


def slot_spin(cfg: dict):
    """Один спин. Возвращает (сетка[ряд][барабан], список выигрышных линий, сумма выплат в «ставках на линию»)."""
    strip, L = cfg["strip"], len(cfg["strip"])
    stops = [secrets.randbelow(L) for _ in range(cfg["reels"])]
    grid = [[strip[(stops[c] + r) % L] for c in range(cfg["reels"])] for r in range(cfg["rows"])]
    wins, total = [], 0
    for li, line in enumerate(cfg["lines"]):
        res = slot_line_pay(cfg, [grid[line[c]][c] for c in range(cfg["reels"])])
        if res:
            p, n, sym = res
            wins.append({"line": li, "cells": [[line[c], c] for c in range(n)], "sym": sym, "pay": p})
            total += p
    sc = cfg.get("scatter")   # скаттер: символ платит в любом месте поля, выплата — множитель ОБЩЕЙ ставки
    if sc:
        cells = [[r, c] for r in range(cfg["rows"]) for c in range(cfg["reels"]) if grid[r][c] == sc["sym"]]
        ks = [k for k in sc["pay"] if k <= len(cells)]
        if ks:
            p = sc["pay"][max(ks)]
            wins.append({"line": -1, "cells": cells, "sym": sc["sym"], "pay": p})
            total += p * len(cfg["lines"])
    return grid, wins, total


# ==== DOGS SLOT BEGIN ====
# 4) «Собачья банда»: 5 барабанов × 3 ряда, 10 линий, вайлд-лепрекон.
#    Бонус: по собаке (любой из трёх) на 1-м, 3-м и 5-м барабанах -> 15 бонусных вращений.
#    В бонусе вайлды выпадают часто и несут иксы; иксы вайлдов на линии перемножаются.
_sysrand = random.SystemRandom()
DOG_SYMS = ("@pug", "@beag", "@rott")
BONUS_SPINS = 15
WILD_MULTS = [2, 3, 5, 10]
WILD_MULT_W = [60, 28, 10, 2]
LINE_MULT_CAP = 200      # потолок общего икса на одной линии
MAX_WIN_X = 3000         # потолок выигрыша за один запуск (включая бонус): ставка × 3000

_DOGS_A = {"🎾": 18, "🦴": 16, "🍖": 14, "@beag": 1, "@pug": 1, "@rott": 1, "@lep": 2}   # барабаны 1, 3, 5
_DOGS_B = {"🎾": 14, "🦴": 12, "🍖": 10, "@beag": 2, "@pug": 2, "@rott": 1, "@lep": 3}   # барабаны 2, 4
_DOGS_BONUS = {"🎾": 12, "🦴": 11, "🍖": 10, "@beag": 2, "@pug": 2, "@rott": 2, "@lep": 4}  # бонус: много вайлдов

SLOTS["dogs"] = {
    "name": "Собачья банда", "emoji": "🐶", "reels": 5, "rows": 3, "lines": SLOTS["pelmen"]["lines"],
    "strips": [_strip(_DOGS_A if c % 2 == 0 else _DOGS_B, 40 + c) for c in range(5)],
    "bstrips": [_strip(_DOGS_BONUS, 70 + c) for c in range(5)],
    "wild": "@lep",
    "pay": {"🎾": {3: 2, 4: 5, 5: 15}, "🦴": {3: 2, 4: 6, 5: 20}, "🍖": {3: 4, 4: 10, 5: 30},
            "@beag": {3: 6, 4: 20, 5: 60}, "@pug": {3: 10, 4: 30, 5: 120}, "@rott": {3: 15, 4: 60, 5: 300},
            "@lep": {3: 15, 4: 60, 5: 300}},
    "bonus": True,
    "info": ("5 барабанов × 3 ряда, 10 линий, выигрыш слева направо от 3 одинаковых. Лепрекон — дикий. "
             f"Собака на 1-м, 3-м и 5-м барабанах одновременно — бонус: {BONUS_SPINS} вращений, где лепреконы "
             "падают часто и несут иксы, а иксы на линии перемножаются!"),
}


def dogs_spin(cfg: dict, bonus: bool = False):
    """Одно вращение -> (сетка, сетка иксов, выигрышные линии, сумма выплат в «ставках на линию»)."""
    strips = cfg["bstrips"] if bonus else cfg["strips"]
    R, W, wild = cfg["rows"], cfg["reels"], cfg["wild"]
    grid = [[None] * W for _ in range(R)]
    mults = [[1] * W for _ in range(R)]
    for c in range(W):
        s = strips[c]
        stop = secrets.randbelow(len(s))
        for r in range(R):
            sym = s[(stop + r) % len(s)]
            grid[r][c] = sym
            if bonus and sym == wild:
                mults[r][c] = _sysrand.choices(WILD_MULTS, weights=WILD_MULT_W)[0]
    wins, total = [], 0
    for li, line in enumerate(cfg["lines"]):
        res = slot_line_pay(cfg, [grid[line[c]][c] for c in range(W)])
        if res:
            p, n, sym = res
            m = 1
            for c in range(n):
                if grid[line[c]][c] == wild:
                    m *= mults[line[c]][c]
            m = min(m, LINE_MULT_CAP)
            wins.append({"line": li, "cells": [[line[c], c] for c in range(n)], "sym": sym, "pay": p, "mult": m})
            total += p * m
    return grid, mults, wins, total


def dogs_trigger(grid) -> bool:
    return all(any(grid[r][c] in DOG_SYMS for r in range(len(grid))) for c in (0, 2, 4))


def dogs_pick(cfg: dict, tries: int, bonus: bool = False):
    """Режим удачи: несколько попыток, берём лучшую (старт бонуса ценится высоко)."""
    best = None
    for _ in range(tries):
        sp = dogs_spin(cfg, bonus)
        score = sp[3] + (150 if (not bonus and dogs_trigger(sp[0])) else 0)
        if best is None or score > best[0]:
            best = (score, sp)
    return best[1]
# ==== DOGS SLOT END ====


# ==== NEW SLOTS BEGIN ====
# 5) «Золото Фараона»: 5×3, 10 линий, дикое солнце, высокая волатильность
SLOTS["pharaoh"] = {
    "name": "Золото Фараона", "emoji": "🏺", "reels": 5, "rows": 3,
    "lines": SLOTS["pelmen"]["lines"],
    "strip": _strip({"🪲": 9, "🐍": 8, "🐪": 6, "🏺": 5, "👑": 3, "🔱": 2, "☀️": 2}, 55),
    "wild": "☀️",
    "pay": {"🪲": {3: 3, 4: 10, 5: 30}, "🐍": {3: 4, 4: 12, 5: 42}, "🐪": {3: 7, 4: 21, 5: 68},
            "🏺": {3: 11, 4: 35, 5: 135}, "👑": {3: 22, 4: 90, 5: 340}, "🔱": {3: 45, 4: 170, 5: 900},
            "☀️": {3: 45, 4: 170, 5: 900}},
    "info": "5 барабанов × 3 ряда, 10 линий, выигрыш слева направо от 3 одинаковых. ☀️ — дикий, заменяет любой символ. Три 🔱 или три ☀️ на линии — x45, пять — x900!",
}

# 6) «Космо-Рейс»: 4 барабана × 3 ряда, 8 линий, дикая звезда
SLOTS["space"] = {
    "name": "Космо-Рейс", "emoji": "🚀", "reels": 4, "rows": 3,
    "lines": [[1, 1, 1, 1], [0, 0, 0, 0], [2, 2, 2, 2], [0, 1, 2, 1], [2, 1, 0, 1],
              [1, 0, 0, 1], [1, 2, 2, 1], [0, 0, 1, 2]],
    "strip": _strip({"🌑": 8, "☄️": 7, "🛰️": 6, "👽": 4, "🛸": 3, "🚀": 2, "🌟": 2}, 66),
    "wild": "🌟",
    "pay": {"🌑": {3: 3, 4: 12}, "☄️": {3: 4, 4: 15}, "🛰️": {3: 6, 4: 25},
            "👽": {3: 12, 4: 50}, "🛸": {3: 25, 4: 120}, "🚀": {3: 60, 4: 300},
            "🌟": {3: 60, 4: 300}},
    "info": "4 барабана × 3 ряда, 8 линий, выигрыш слева направо от 3 одинаковых. 🌟 — дикая звезда, заменяет любой символ. Четыре 🚀 — x300!",
}

# 7) «Сладкая жизнь»: 3×3, 9 линий, частые небольшие выигрыши
SLOTS["candy"] = {
    "name": "Сладкая жизнь", "emoji": "🍭", "reels": 3, "rows": 3,
    "lines": [[0, 0, 0], [1, 1, 1], [2, 2, 2], [0, 1, 2], [2, 1, 0], [0, 1, 0], [2, 1, 2], [1, 0, 1], [1, 2, 1]],
    "strip": _strip({"🍬": 8, "🍩": 7, "🧁": 6, "🍰": 4, "🍭": 2, "🍫": 1}, 77),
    "wild": None,
    "pay": {"🍬": {2: 2, 3: 10}, "🍩": {3: 13}, "🧁": {3: 18}, "🍰": {3: 45}, "🍭": {3: 130}, "🍫": {3: 400}},
    "info": "3 барабана × 3 ряда, 9 линий. Две 🍬 слева — уже выигрыш, три 🍫 — джекпот x400!",
}

# ==== DEEP & JADE SLOTS BEGIN ====
# 9) «Книга Глубин»: 5×3, 10 линий. Книга — дикий символ и одновременно скаттер (платит в любом месте поля). RTP ≈ 92%.
SLOTS["deep"] = {
    "name": "Книга Глубин", "emoji": "", "reels": 5, "rows": 3,
    "lines": SLOTS["pelmen"]["lines"],
    "strip": _strip({"d_J": 8, "d_Q": 8, "d_K": 7, "d_A": 7, "d_shell": 6, "d_pearl": 5, "d_anchor": 4, "d_trident": 3, "d_book": 3}, 101),
    "wild": "d_book",
    "pay": {"d_J": {3: 5, 4: 15, 5: 40}, "d_Q": {3: 5, 4: 15, 5: 40}, "d_K": {3: 6, 4: 20, 5: 60}, "d_A": {3: 6, 4: 20, 5: 60},
            "d_shell": {3: 10, 4: 35, 5: 110}, "d_pearl": {3: 15, 4: 50, 5: 180}, "d_anchor": {3: 25, 4: 90, 5: 300},
            "d_trident": {3: 40, 4: 150, 5: 600}, "d_book": {3: 60, 4: 250, 5: 1000}},
    "scatter": {"sym": "d_book", "pay": {3: 4, 4: 20, 5: 100}},
    "info": ("5 барабанов × 3 ряда, 10 линий, выигрыш слева направо от 3 одинаковых. Книга — дикий символ, заменяет любой, "
             "и одновременно скаттер: 3, 4 или 5 книг в любом месте поля платят x4, x20 или x100 от общей ставки."),
}

# 10) «Нефритовый Дракон»: 5×3, 10 линий. Дракон — дикий символ, жемчужина — скаттер. RTP ≈ 95%.
SLOTS["jade"] = {
    "name": "Нефритовый Дракон", "emoji": "", "reels": 5, "rows": 3,
    "lines": SLOTS["pelmen"]["lines"],
    "strip": _strip({"j_J": 8, "j_Q": 8, "j_K": 7, "j_A": 7, "j_coin": 6, "j_lantern": 5, "j_fan": 4, "j_koi": 3, "j_dragon": 4, "j_pearl": 3}, 202),
    "wild": "j_dragon",
    "pay": {"j_J": {3: 5, 4: 15, 5: 40}, "j_Q": {3: 5, 4: 15, 5: 40}, "j_K": {3: 6, 4: 20, 5: 60}, "j_A": {3: 6, 4: 20, 5: 60},
            "j_coin": {3: 10, 4: 35, 5: 110}, "j_lantern": {3: 15, 4: 50, 5: 180}, "j_fan": {3: 25, 4: 90, 5: 300},
            "j_koi": {3: 40, 4: 150, 5: 600}, "j_dragon": {3: 60, 4: 250, 5: 1000}},
    "scatter": {"sym": "j_pearl", "pay": {3: 4, 4: 20, 5: 100}},
    "info": ("5 барабанов × 3 ряда, 10 линий, выигрыш слева направо от 3 одинаковых. Дракон — дикий символ, заменяет любой, кроме жемчужины. "
             "Жемчужина — скаттер: 3, 4 или 5 в любом месте поля платят x4, x20 или x100 от общей ставки."),
}
# ==== DEEP & JADE SLOTS END ====

# ==== SUPREME HOT BEGIN ====
# 8) «Supreme Hot»: 3×3, Reel Ways Pay (27 путей), отдельный экран в стиле оригинала.
#    Выигрыш — 3 одинаковых символа на трёх барабанах подряд, в любых рядах. Каждый путь платит «х ставки»,
#    выигрыши по разным путям складываются. 9 одинаковых фруктов на всём поле — общий выигрыш x2.
#    Четыре джекпота мастей (♦ ♣ ♥ ♠) — случайные, выплата = множитель × ставка; шанс «1 из N» на каждое вращение.
SH_FRUITS = ("cherry", "apricot", "apple", "grapes")
SH_PAY = {"cherry": 2, "apricot": 2, "apple": 2, "grapes": 2, "bell": 16, "star": 16, "bar": 20, "dollar": 40, "seven": 60}
SH_STRIP_COUNTS = [      # у каждого барабана своя лента (по 40 позиций); подбор — RTP базовой игры ≈ 91.2%
    {"cherry": 13, "apricot": 5, "apple": 3, "grapes": 10, "bell": 1, "star": 3, "bar": 3, "dollar": 1, "seven": 1},
    {"cherry": 1, "apricot": 3, "apple": 13, "grapes": 4, "bell": 9, "star": 4, "bar": 1, "dollar": 4, "seven": 1},
    {"cherry": 11, "apricot": 13, "apple": 5, "grapes": 6, "bell": 1, "star": 1, "bar": 1, "dollar": 1, "seven": 1},
]
SH_JACKPOTS = [          # (ключ масти, x ставки, шанс «1 из N» на вращение) — по убыванию; суммарно ≈ +3.3% к RTP
    ("spade", 2500, 300000), ("heart", 500, 60000), ("club", 100, 12000), ("diamond", 25, 3000),
]

SLOTS["superhot"] = {
    "name": "Supreme Hot", "emoji": "🔥", "reels": 3, "rows": 3,
    "lines": [[a, b, c] for a in range(3) for b in range(3) for c in range(3)],
    "strips": [_strip(cnt, 500 + i) for i, cnt in enumerate(SH_STRIP_COUNTS)],
    "wild": None, "ways": True, "min_bet": 1,
    "pay": {k: {3: v} for k, v in SH_PAY.items()},
    "jackpots": SH_JACKPOTS,
    "info": ("3 барабана × 3 ряда, Reel Ways Pay: 27 путей выплат. Три одинаковых символа на трёх барабанах подряд (в любых рядах) — выигрыш, "
             "выигрыши по разным путям складываются. 9 одинаковых фруктов на всём поле — общий выигрыш x2."),
}


def sh_spin(cfg: dict):
    """Один спин «Supreme Hot» -> (сетка[ряд][барабан], выигрыши, сумма в «ставках», x2?, джекпот или None).
    Выигрыш по символу = множитель × число путей (произведение числа таких символов на барабанах)."""
    grid = [[None] * 3 for _ in range(3)]
    for c in range(3):
        s = cfg["strips"][c]
        stop = secrets.randbelow(len(s))
        for r in range(3):
            grid[r][c] = s[(stop + r) % len(s)]
    wins, total = [], 0
    for sym, table in cfg["pay"].items():
        cols = [[r for r in range(3) if grid[r][c] == sym] for c in range(3)]
        if all(cols):
            ways = len(cols[0]) * len(cols[1]) * len(cols[2])
            pay = table[3] * ways
            wins.append({"sym": sym, "ways": ways, "pay": pay, "cells": [[r, c] for c in range(3) for r in cols[c]]})
            total += pay
    x2 = bool(total) and grid[0][0] in SH_FRUITS and all(grid[r][c] == grid[0][0] for r in range(3) for c in range(3))
    if x2:
        total *= 2
    jp = None
    for name, x, n in cfg["jackpots"]:
        if secrets.randbelow(n) == 0:
            jp = {"suit": name, "x": x}
            break
    return grid, wins, total, x2, jp
# ==== SUPREME HOT END ====

# 9) «Монетный удар» (Coin Strike: Hold and Win): 3×3, 5 линий + бонус-игра с респинами
#    Бонус-игра: монета-Бонус хотя бы на каждом из 3 барабанов -> монеты фиксируются, 3 респина (каждый новый символ обновляет до 3).
#    Strike-монета падает только на 2-й барабан: забирает значения всех монет на поле (вкл. джекпоты) и остаётся до конца бонуса.
#    Strike вместе с монетами и в основной игре — выплата суммы монет. Номиналы x1–x15 ставки, MINI x25, MINOR x50, MAJOR x150, GRAND x1000.
_coin_rand = random.SystemRandom()
COIN_RESPINS = 3
COIN_VALS = [1, 2, 3, 5, 7, 10, 15]
COIN_VAL_W = [28, 24, 17, 13, 9, 6, 3]
COIN_JACKS = [("MINI", 25, 22), ("MINOR", 50, 9), ("MAJOR", 150, 3), ("GRAND", 1000, 1)]   # (имя, x ставки, вес на 1000 монет)
CS_BASE_W = {"🍒": 26, "🍊": 20, "🍉": 15, "🍇": 11, "BAR": 6}
CS_P_COIN, CS_P_STRIKE = 0.068, 0.07       # основная игра: шанс монеты (барабаны 1 и 3) / Strike (только барабан 2) в клетке
CS_B_COIN = 0.045                          # бонус-игра: шанс монеты в каждой из 6 клеток (барабаны 1 и 3) за респин
CS_B_STRIKE = 0.04                         # бонус-игра: шанс нового Strike в пустой клетке 2-го барабана за респин (всего до 3)
CS_MAX_RESPINS = 80                        # страховка от бесконечного бонуса
CS_LINES = [[0, 0, 0], [1, 1, 1], [2, 2, 2], [0, 1, 2], [2, 1, 0]]

SLOTS["coinstrike"] = {
    "name": "Монетный удар", "emoji": "💰", "reels": 3, "rows": 3, "lines": CS_LINES, "strip": [], "wild": None,
    "pay": {"🍒": {3: 4}, "🍊": {3: 7}, "🍉": {3: 11}, "🍇": {3: 22}, "BAR": {3: 75}},
    "hold": True,
    "info": (f"3 барабана × 3 ряда, 5 линий. На 2-м барабане выпадает только Strike-монета. Монета на 1-м и 3-м барабанах + Strike на 2-м "
             f"запускает Бонус-игру: Strike стоит в центре, по бокам крутятся монеты, а в бонусе могут выпасть ещё два Strike (максимум 3) — каждый собирает все монеты. {COIN_RESPINS} респина, каждая выпавшая монета возвращает "
             f"их до {COIN_RESPINS}, а Strike сразу забирает её. Номиналы x1–x15 ставки, MINI x25, MINOR x50, MAJOR x150, GRAND x1000!"),
}


def coin_roll():
    """Одна монета -> (x ставки, название джекпота или '')."""
    r = _coin_rand.randrange(1000)
    for name, x, w in COIN_JACKS:
        if r < w:
            return x, name
        r -= w
    return _coin_rand.choices(COIN_VALS, weights=COIN_VAL_W)[0], ""


def coin_bonus(coins: dict, strike_cells: list) -> dict:
    """Бонус-игра: Strike стоит на 2-м барабане, на 1-м и 3-м крутятся монеты. 3 респина; выпал новый символ (монета или Strike) -> снова 3.
    Выпавшие монеты сразу забирают ВСЕ Strike на поле (каждый получает полную сумму), на поле монеты не остаются.
    Ещё Strike могут выпасть на пустые клетки 2-го барабана (всего до 3) и остаются до конца. Выплата = сумма значений всех Strike. Числа — в «ставках»."""
    strikes = [tuple(c) for c in strike_cells]
    initial = [[r, c, v, j] for (r, c), (v, j) in coins.items()]
    init_collect = None
    total = 0
    if initial:
        val = sum(v for v, _ in coins.values())
        total += val * len(strikes)
        init_collect = {"cell": list(strikes[0]), "value": val, "coins": initial}
    steps, left = [], COIN_RESPINS
    while left > 0 and len(steps) < CS_MAX_RESPINS:
        new, nstr = [], []
        for r in range(3):
            for c in (0, 2):
                if _coin_rand.random() < CS_B_COIN:
                    v, j = coin_roll()
                    new.append([r, c, v, j])
        for r in range(3):                                   # новые Strike — только на пустые клетки 2-го барабана, всего не больше 3
            if (r, 1) not in strikes and len(strikes) < 3 and _coin_rand.random() < CS_B_STRIKE:
                strikes.append((r, 1))
                nstr.append((r, 1))
        collect = []
        if new:
            val = sum(v for _, _, v, _ in new)
            total += val * len(strikes)
            collect = [{"cell": list(cell), "value": val, "coins": new} for cell in strikes]
        left = COIN_RESPINS if (new or nstr) else left - 1
        steps.append({"new": new, "strike": [list(c) for c in nstr], "collect": collect, "left": left})
    grand = any(j == "GRAND" for *_, j in initial) or any(j == "GRAND" for st in steps for *_, j in st["new"])
    return {"mode": "bonus", "initial": initial, "strikes": [list(c) for c in strike_cells], "init_collect": init_collect,
            "steps": steps, "rest": [], "total": total, "grand": grand}


def coin_spin(cfg: dict):
    """Один запуск -> (сетка, выигрышные линии, сумма линий, hold или None). hold.total — в «ставках» (x общей ставки).
    В сетке монета записана как 'c:<x>' или 'c:<JACKPOT>', Strike — 'STRIKE' (только на барабане 2)."""
    syms, w = list(CS_BASE_W), list(CS_BASE_W.values())
    grid, coins = [[None] * 3 for _ in range(3)], {}
    srows = [r for r in range(3) if _coin_rand.random() < CS_P_STRIKE]   # на 2-м барабане в основной игре максимум один Strike
    srow = _coin_rand.choice(srows) if srows else None
    for c in range(3):
        for r in range(3):
            x = _coin_rand.random()
            if c == 1 and r == srow:
                grid[r][c] = "STRIKE"
            elif c != 1 and x < CS_P_COIN:
                coins[(r, c)] = coin_roll()
            else:
                grid[r][c] = _coin_rand.choices(syms, weights=w)[0]
    wins, total = [], 0
    for li, line in enumerate(CS_LINES):
        s = [grid[line[c]][c] for c in range(3)]
        if s[0] and s[0] == s[1] == s[2] and s[0] in cfg["pay"]:
            p = cfg["pay"][s[0]][3]
            wins.append({"line": li, "cells": [[line[c], c] for c in range(3)], "sym": s[0], "pay": p})
            total += p
    for (r, c), (v, j) in coins.items():
        grid[r][c] = f"c:{j or v}"
    strikes = [(r, 1) for r in range(3) if grid[r][1] == "STRIKE"]
    if strikes and any(c == 0 for _, c in coins) and any(c == 2 for _, c in coins):   # монета + Strike + монета -> Бонус-игра
        return grid, wins, total, coin_bonus(coins, strikes)
    if strikes and coins:                                    # Coin Strike в основной игре
        val = sum(v for v, _ in coins.values())
        return grid, wins, total, {"mode": "strike", "cells": [list(c) for c in strikes], "total": val,
                                   "coins": [[r, c, v, j] for (r, c), (v, j) in coins.items()]}
    return grid, wins, total, None
# ==== NEW SLOTS END ====


def slot_public(key: str) -> dict:
    cfg = SLOTS[key]
    syms = sorted(cfg["pay"], key=lambda s: -max(cfg["pay"][s].values()))
    out = {
        "name": cfg["name"], "emoji": cfg["emoji"], "reels": cfg["reels"], "rows": cfg["rows"],
        "lines": len(cfg["lines"]), "min_bet": cfg.get("min_bet", len(cfg["lines"])), "wild": cfg["wild"],
        "symbols": syms, "pay": cfg["pay"], "info": cfg["info"], "bonus": bool(cfg.get("bonus")),
    }
    if cfg.get("ways"):
        out["ways"] = True
        out["fruits"] = list(SH_FRUITS)
        out["jackpots"] = [[n, x] for n, x, _ in cfg["jackpots"]]
    if cfg.get("bonus"):
        out["bonus_spins"] = BONUS_SPINS
        out["mults"] = WILD_MULTS
    if cfg.get("scatter"):
        out["scatter"] = cfg["scatter"]
        out["symbols"] = syms + [cfg["scatter"]["sym"]]
    if cfg.get("hold"):
        out["hold"] = True
        out["symbols"] = syms + ["c:2", "c:5", "c:10"]
        out["jackpots"] = [[n, x] for n, x, _ in COIN_JACKS]
    return out


@app.post("/api/slot/config")
async def slot_config(req: Request):
    await body_user(req)
    return {"slots": {k: slot_public(k) for k in SLOTS}}


@app.post("/api/slot/spin")
async def slot_spin_api(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    key = body.get("slot")
    cfg = SLOTS.get(key)
    if cfg is None:
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    n_lines = len(cfg["lines"])
    min_bet = cfg.get("min_bet", n_lines)            # у слотов с путями (Supreme Hot) минимум — 1 монета
    pack_id = body.get("pack_id")
    free = pack_id is not None                       # бесплатное вращение: фриспин или фрибет
    bet = 0
    if free:
        try:
            pack_id = int(pack_id)
        except (TypeError, ValueError):
            return JSONResponse({"error": "no_pack"}, status_code=400)
    else:
        try:
            bet = int(body.get("bet"))
        except (TypeError, ValueError):
            return JSONResponse({"error": "bad_bet"}, status_code=400)
        if bet < min_bet or bet > MAX_BET:           # минимум 1 монета на линию
            return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:  # атомарно: проверка баланса + списание/начисление
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        if free:
            pk = db.execute("SELECT bet, kind FROM freespins WHERE id=? AND user_id=? AND spins_left>0",
                            (pack_id, uid)).fetchone()
            if not pk:
                return JSONResponse({"error": "no_pack", "packs": packs_nolock(uid)}, status_code=409)
            bet = pk[0]
            if bet < min_bet:
                return JSONResponse({"error": "pack_bet_low", "need": min_bet}, status_code=400)
        else:
            bal = get_balance(uid)
            if bet > bal:
                return JSONResponse({"error": "no_money", "balance": bal}, status_code=400)
        tries = luck_tries(uid)
        if cfg.get("bonus"):
            grid, mults, wins, total = dogs_pick(cfg, tries)          # результат выбирает только сервер
            base = bet * total // n_lines
            bonus = None
            if dogs_trigger(grid):                                    # собаки на 1-м, 3-м и 5-м барабанах
                spins, bonus_pay = [], 0
                for _ in range(BONUS_SPINS):
                    g2, m2, w2, t2 = dogs_pick(cfg, tries, bonus=True)
                    win2 = bet * t2 // n_lines
                    bonus_pay += win2
                    spins.append({"grid": g2, "mults": m2, "wins": w2, "win": win2})
                bonus_pay = min(bonus_pay, bet * MAX_WIN_X)
                bonus = {"spins": spins, "total": bonus_pay}
            payout = min(base + (bonus["total"] if bonus else 0), bet * MAX_WIN_X)
            result = {"grid": grid, "mults": mults, "wins": wins, "base_payout": base, "bonus": bonus}
            tag = " +bonus" if bonus else ""
        elif cfg.get("hold"):                                         # Hold & Win («Монетный удар»)
            best = None
            for _ in range(tries):                                    # режим удачи: лучший из нескольких запусков
                sp = coin_spin(cfg)
                score = sp[2] / n_lines + (sp[3]["total"] if sp[3] else 0)
                if best is None or score > best[0]:
                    best = (score, sp)
            grid, wins, total, hold = best[1]
            base = bet * total // n_lines
            hold_pay = min(bet * hold["total"], bet * MAX_WIN_X) if hold else 0
            if hold:
                hold["pay"] = hold_pay
            payout = min(base + hold_pay, bet * MAX_WIN_X)
            result = {"grid": grid, "wins": wins, "base_payout": base, "hold": hold}
            tag = " +hold" if hold else ""
        elif cfg.get("ways"):                                         # Supreme Hot: 27 путей + джекпоты мастей
            best = None
            for _ in range(tries):                                    # режим удачи: лучший из нескольких запусков
                sp = sh_spin(cfg)
                score = sp[2] + (sp[4]["x"] if sp[4] else 0)
                if best is None or score > best[0]:
                    best = (score, sp)
            grid, wins, total, x2, jp = best[1]
            for w in wins:
                w["win"] = bet * w["pay"]
            if jp:
                jp["pay"] = bet * jp["x"]
            base = bet * total
            payout = base + (jp["pay"] if jp else 0)
            result = {"grid": grid, "wins": wins, "x2": x2, "jackpot": jp, "base_payout": base}
            tag = f" +jackpot {jp['suit']}" if jp else ""
        else:
            best = None
            for _ in range(tries):                                    # режим удачи: берём лучший из нескольких бросков
                sp = slot_spin(cfg)
                if best is None or sp[2] > best[2]:
                    best = sp
            grid, wins, total = best
            payout = bet * total // n_lines
            result = {"grid": grid, "wins": wins}
            tag = ""
        if free:
            payout = min(payout, FREE_MAX_WIN)                        # потолок выигрыша с бесплатного вращения
            db.execute("UPDATE freespins SET spins_left=spins_left-1 WHERE id=?", (pack_id,))
            db.execute("DELETE FROM freespins WHERE spins_left<=0")
            delta, kind_tag = payout, "free "
        else:
            wager_play(uid, bet)
            delta, kind_tag = payout - bet, ""
        reason = f"{kind_tag}slot {key} {'win' if payout else 'lose'}{tag}"
        if delta:
            bal = add_balance(uid, delta, reason)
        else:
            db.commit()
            bal = get_balance(uid)
        result.update({"payout": payout, "bet": bet, "balance": bal, "free": free, "packs": packs_nolock(uid)})
        RISK.pop(uid, None)                                           # новый спин сжигает прошлый риск
        if cfg.get("ways") and not free and payout > 0:
            RISK[uid] = {"amt": payout, "n": 0}
            result["risk"] = {"amt": payout, "n": 0, "max": RISK_MAX_ROUNDS}
    return result


# ---- «Риск» (удвоение) для Supreme Hot: угадай цвет карты, 50/50; выигрыш уже на балансе, при проигрыше он списывается ----
RISK = {}
RISK_MAX_ROUNDS = 5


@app.post("/api/slot/risk")
async def slot_risk(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        st = RISK.get(uid)
        if not st:
            return JSONResponse({"error": "no_risk"}, status_code=409)
        if body.get("collect"):
            RISK.pop(uid, None)
            return {"collected": st["amt"], "balance": get_balance(uid)}
        pick = body.get("pick")
        if pick not in ("red", "black") or st["n"] >= RISK_MAX_ROUNDS:
            return JSONResponse({"error": "bad_pick"}, status_code=400)
        card = secrets.choice(["red", "black"])
        amt = st["amt"]
        if card == pick:
            bal = add_balance(uid, amt, "slot superhot risk win")
            st["amt"], st["n"] = amt * 2, st["n"] + 1
            if st["n"] >= RISK_MAX_ROUNDS:
                RISK.pop(uid, None)
            return {"won": True, "card": card, "amt": amt * 2, "n": st["n"], "max": RISK_MAX_ROUNDS, "balance": bal}
        bal = add_balance(uid, -amt, "slot superhot risk lose")
        RISK.pop(uid, None)
        return {"won": False, "card": card, "amt": 0, "balance": bal}


@app.post("/api/slot/history")
async def slot_history(req: Request):
    """История слота за последние 30 дней — изменения баланса после каждого вращения (вкладка «История игры»)."""
    body, user = await body_user(req)
    key = body.get("slot")
    if key not in SLOTS:
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:
        rows = db.execute(
            "SELECT ts, delta, reason FROM tx WHERE user_id=? AND ts>=? AND (reason LIKE ? OR reason LIKE ?) ORDER BY ts DESC LIMIT 100",
            (user["id"], time.time() - 30 * 86400, f"slot {key} %", f"free slot {key} %")).fetchall()
    return {"items": [{"ts": t, "delta": d, "free": r.startswith("free "), "jackpot": "+jackpot" in r} for t, d, r in rows]}


# ---------- Пополнение счёта (Crypto Pay) ----------
# Бот ТОЛЬКО принимает деньги: создаёт счёт в @CryptoBot, ждёт оплату (вебхук + опрос) и зачисляет монеты.
# Вывод по-прежнему ручной (см. раздел «Касса: вывод средств»).
async def crypto(method: str, **params):
    if not CRYPTO_TOKEN:
        raise RuntimeError("CRYPTOBOT_TOKEN не задан")
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{CRYPTO_API}/{method}", json=params, headers={"Crypto-Pay-API-Token": CRYPTO_TOKEN})
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Crypto Pay {method}: {data.get('error')}")
    return data["result"]


def _ref_bonus_nolock(uid: int, coins: int):
    """Первый депозит друга от REF_MIN_USDT -> бонус пригласившему. Под db_lock. -> (id, имя друга, баланс) или None."""
    if coins < REF_MIN_COINS:
        return None
    ref = db.execute("SELECT referrer_id FROM referrals WHERE user_id=? AND rewarded=0", (uid,)).fetchone()
    if not ref:
        return None
    db.execute("UPDATE referrals SET rewarded=1, reward_ts=? WHERE user_id=?", (time.time(), uid))
    ref_bal = add_balance(ref[0], REF_BONUS_COINS, f"referral bonus (friend {uid})")
    fr = db.execute("SELECT first_name FROM users WHERE user_id=?", (uid,)).fetchone()
    return ref[0], (fr[0] if fr and fr[0] else "ваш друг"), ref_bal


async def settle_invoice(inv: dict) -> str:
    """Обрабатывает счёт Crypto Pay (из вебхука или опроса). Идемпотентно: монеты зачисляются один раз.
    Возвращает 'done' | 'expired' | 'skip'."""
    inv_id, st = inv.get("invoice_id"), inv.get("status")
    if inv_id is None or st not in ("paid", "expired"):
        return "skip"
    with db_lock:
        row = db.execute("SELECT id, user_id, amount, status FROM deposits WHERE invoice_id=?", (inv_id,)).fetchone()
        if not row:
            return "skip"
        dep_id, uid, coins, cur = row
        if st == "expired":
            if cur in ("new", "pending"):
                db.execute("UPDATE deposits SET status='expired' WHERE id=?", (dep_id,))
                db.commit()
                return "expired"
            return "skip"
        if cur == "done":
            return "skip"
        try:   # сверяем, что счёт именно на ту сумму: в USD (любая валюта оплаты) или в USDT (старый формат)
            same = Decimal(str(inv.get("amount"))) == Decimal(usdt_str(coins))
            if inv.get("currency_type") == "fiat":
                ok_sum = same and inv.get("fiat") == "USD"
            else:
                ok_sum = same and inv.get("asset") == "USDT"
        except Exception:
            ok_sum = False
        if not ok_sum:
            return "skip"
        db.execute("UPDATE deposits SET status='done' WHERE id=?", (dep_id,))
        new_bal = add_balance(uid, coins, f"deposit #{dep_id}")
        ref_note = _ref_bonus_nolock(uid, coins)
        db.commit()
        who = db.execute("SELECT first_name, username FROM users WHERE user_id=?", (uid,)).fetchone() or ("", "")
    paid_with = f"{inv.get('paid_amount')} {inv.get('paid_asset')}" if inv.get("paid_asset") else "USDT"
    await tg("sendMessage", chat_id=uid, parse_mode="HTML",
             text=f"✅ <b>Оплата получена!</b>\n\nНа счёт зачислено: <b>+{coins} {CURRENCY}</b> (${usdt_str(coins)})\n"
                  f"Ваш баланс: <b>{new_bal} {CURRENCY}</b>\n\nУдачной игры! 🍀",
             reply_markup={"inline_keyboard": [[{"text": "🎰 Играть", "web_app": {"url": BASE_URL}}]]})
    await tg("sendMessage", chat_id=OWNER_ID,
             text=f"💰 Пополнение #{dep_id}: ${usdt_str(coins)} = {coins} {CURRENCY}\nОплачено: {paid_with}\n"
                  f"От: {who[0] or '—'} @{who[1] or '—'} (id {uid})")
    if ref_note:
        await tg("sendMessage", chat_id=ref_note[0],
                 text=f"🎉 {ref_note[1]} пополнил счёт — вам начислен бонус {REF_BONUS_USDT} USDT "
                      f"(+{REF_BONUS_COINS} {CURRENCY})!\nБаланс: {ref_note[2]} {CURRENCY}")
    return "done"


async def poll_invoices(ids: list):
    """Спрашиваем у Crypto Pay статус счетов и обрабатываем оплаченные/просроченные."""
    if not ids or not CRYPTO_TOKEN:
        return
    res = await crypto("getInvoices", invoice_ids=",".join(str(i) for i in ids), count=100)
    for inv in (res.get("items") if isinstance(res, dict) else res) or []:
        await settle_invoice(inv)


async def deposit_poller():
    """Подстраховка на случай, если вебхук не настроен или потерялся: раз в ~10 секунд проверяем ожидающие счета."""
    while True:
        try:
            await asyncio.sleep(10)
            with db_lock:
                ids = [r[0] for r in db.execute(
                    "SELECT invoice_id FROM deposits WHERE status='pending' AND invoice_id IS NOT NULL AND ts>? "
                    "ORDER BY ts DESC LIMIT 100", (time.time() - 2 * 24 * 3600,)).fetchall()]
            await poll_invoices(ids)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("deposit_poller:", e)


@app.post("/api/deposit/create")
async def deposit_create(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        amount = int(body.get("amount"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "Введите количество монет — целое число"}, status_code=400)
    if amount < MIN_DEPOSIT or amount > MAX_DEPOSIT:
        return JSONResponse({"error": f"От {MIN_DEPOSIT} до {MAX_DEPOSIT} монет"}, status_code=400)
    if not CRYPTO_TOKEN:
        return JSONResponse({"error": "Оплата временно недоступна, попробуйте позже"}, status_code=503)
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        recent = db.execute(
            "SELECT COUNT(*) FROM deposits WHERE user_id=? AND ts>?", (uid, time.time() - 3600)
        ).fetchone()[0]
        if recent >= 10:
            return JSONResponse({"error": "Слишком много заявок, попробуйте позже"}, status_code=429)
        cur = db.execute(
            "INSERT INTO deposits(user_id, ts, amount, status) VALUES(?,?,?,'new')", (uid, time.time(), amount)
        )
        db.commit()
        dep_id = cur.lastrowid
    usdt = usdt_str(amount)
    params = dict(currency_type="fiat", fiat="USD", accepted_assets=CRYPTO_ASSETS, amount=usdt,
                  description=f"Пополнение: {amount} монет", payload=f"dep:{dep_id}:{uid}", expires_in=INVOICE_TTL,
                  allow_comments=False, allow_anonymous=False)
    bot = await ensure_bot_username()
    if bot:   # после оплаты в Crypto Bot появится кнопка «Вернуться в бота»
        params.update(paid_btn_name="openBot", paid_btn_url=f"https://t.me/{bot}")
    try:
        try:
            inv = await crypto("createInvoice", **params)
        except Exception as e:      # на случай, если какая-то из валют недоступна приложению — выставляем счёт в USDT
            print("createInvoice (multi-asset) failed, fallback to USDT:", e)
            for k in ("currency_type", "fiat", "accepted_assets"):
                params.pop(k)
            inv = await crypto("createInvoice", asset="USDT", **params)
    except Exception as e:
        print("createInvoice:", e)
        with db_lock:
            db.execute("UPDATE deposits SET status='failed' WHERE id=?", (dep_id,))
            db.commit()
        return JSONResponse({"error": "Не удалось создать счёт, попробуйте через минуту"}, status_code=502)
    url = inv.get("mini_app_invoice_url") or inv.get("bot_invoice_url") or inv.get("pay_url") or ""
    with db_lock:
        db.execute("UPDATE deposits SET status='pending', invoice_id=?, pay_url=? WHERE id=?",
                   (inv["invoice_id"], url, dep_id))
        db.commit()
    return {"id": dep_id, "amount": amount, "usdt": usdt, "currency": "USDT", "pay_url": url, "ttl": INVOICE_TTL}


@app.post("/api/deposit/status")
async def deposit_status(req: Request):
    """Приложение спрашивает, оплачен ли счёт. Заодно сами проверяем его в Crypto Pay."""
    body, user = await body_user(req)
    uid = user["id"]
    try:
        dep_id = int(body.get("id"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "Ошибка"}, status_code=400)
    with db_lock:
        row = db.execute("SELECT status, invoice_id FROM deposits WHERE id=? AND user_id=?", (dep_id, uid)).fetchone()
    if not row:
        return JSONResponse({"error": "Счёт не найден"}, status_code=404)
    if row[0] == "pending" and row[1]:
        try:
            await poll_invoices([row[1]])
        except Exception as e:
            print("deposit_status:", e)
    with db_lock:
        st = db.execute("SELECT status FROM deposits WHERE id=?", (dep_id,)).fetchone()[0]
        bal = get_balance(uid)
    return {"status": st, "balance": bal}


@app.post("/cryptopay/webhook")
async def cryptopay_webhook(req: Request):
    """Вебхук Crypto Pay (необязателен, т.к. есть опрос). Адрес: BASE_URL/cryptopay/webhook"""
    raw = await req.body()
    sig = req.headers.get("crypto-pay-api-signature", "")
    key = hashlib.sha256(CRYPTO_TOKEN.encode()).digest()
    mine = hmac.new(key, raw, hashlib.sha256).hexdigest()
    if not CRYPTO_TOKEN or not hmac.compare_digest(mine, sig):
        raise HTTPException(403)
    try:
        upd = json.loads(raw)
    except ValueError:
        raise HTTPException(400)
    if upd.get("update_type") == "invoice_paid" and isinstance(upd.get("payload"), dict):
        await settle_invoice(upd["payload"])
    return {"ok": True}


@app.post("/api/admin/deposits")
async def admin_deposits(req: Request):
    await body_admin(req)
    with db_lock:
        rows = db.execute(
            "SELECT d.id, d.user_id, u.first_name, u.username, d.amount, d.ts FROM deposits d "
            "LEFT JOIN users u ON u.user_id=d.user_id WHERE d.status='claimed' ORDER BY d.ts DESC LIMIT 30"
        ).fetchall()
    return {"items": [{"id": a, "user_id": b, "name": c or "", "username": d or "", "amount": e, "usdt": usdt_str(e), "ts": f}
                      for a, b, c, d, e, f in rows]}


@app.post("/api/admin/deposit_ok")
async def admin_deposit_ok(req: Request):
    body, _ = await body_admin(req)
    try:
        dep_id = int(body.get("id"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "Ошибка"}, status_code=400)
    approve = bool(body.get("ok"))
    with db_lock:
        row = db.execute("SELECT user_id, amount FROM deposits WHERE id=? AND status='claimed'", (dep_id,)).fetchone()
        if not row:
            return JSONResponse({"error": "Заявка не найдена или уже обработана"}, status_code=404)
        db.execute("UPDATE deposits SET status=? WHERE id=?", ("done" if approve else "rejected", dep_id))
        new_bal = add_balance(row[0], row[1], f"deposit #{dep_id}") if approve else None
        ref_note = _ref_bonus_nolock(row[0], row[1]) if approve else None
        db.commit()
    if approve:
        await tg("sendMessage", chat_id=row[0],
                 text=f"✅ Пополнение на {usdt_str(row[1])} USDT зачислено: +{row[1]} {CURRENCY}\nБаланс: {new_bal} {CURRENCY}")
    else:
        await tg("sendMessage", chat_id=row[0],
                 text=f"❌ Заявка на пополнение #{dep_id} отклонена. Если вы оплатили — напишите нам прямо в этот чат.")
    if ref_note:
        await tg("sendMessage", chat_id=ref_note[0],
                 text=f"🎉 {ref_note[1]} пополнил счёт — вам начислен бонус {REF_BONUS_USDT} USDT "
                      f"(+{REF_BONUS_COINS} {CURRENCY})!\nБаланс: {ref_note[2]} {CURRENCY}")
    return {"ok": True, "approved": approve}




# ---------- Управление админами (только владелец) ----------
async def body_owner(req: Request):
    body, user = await body_user(req)
    if user["id"] != OWNER_ID:
        raise HTTPException(403, "owner only")
    return body, user



# ---------- Просмотр базы данных (только владелец, только чтение) ----------
DB_HIDDEN = {"email_codes"}          # хеши кодов из писем не показываем
DB_PAGE = 20


def _db_tables_nolock() -> list:
    rows = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    return [r[0] for r in rows if r[0] not in DB_HIDDEN]


@app.post("/api/admin/db/tables")
async def dbv_tables(req: Request):
    await body_owner(req)
    with db_lock:
        out = []
        for t in _db_tables_nolock():
            n = db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            out.append({"name": t, "rows": n})
    return {"tables": out, "path": DB_PATH}


@app.post("/api/admin/db/rows")
async def dbv_rows(req: Request):
    body, _ = await body_owner(req)
    table = str(body.get("table", ""))
    q = str(body.get("q", "")).strip()[:100]
    try:
        page = max(0, int(body.get("page") or 0))
    except (TypeError, ValueError):
        page = 0
    with db_lock:
        if table not in _db_tables_nolock():
            return JSONResponse({"error": "Нет такой таблицы"}, status_code=404)
        cols = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")').fetchall()]
        where, args = "", []
        if q:
            where = " WHERE " + " OR ".join(f'CAST("{c}" AS TEXT) LIKE ?' for c in cols)
            args = [f"%{q}%"] * len(cols)
        total = db.execute(f'SELECT COUNT(*) FROM "{table}"{where}', args).fetchone()[0]
        rows = db.execute(f'SELECT * FROM "{table}"{where} ORDER BY rowid DESC LIMIT ? OFFSET ?',
                          args + [DB_PAGE, page * DB_PAGE]).fetchall()
    return {"cols": cols, "rows": [list(r) for r in rows], "total": total, "page": page, "per_page": DB_PAGE}


def _dbv_find_user_nolock(target: str):
    t = target.strip()
    if not t:
        return None
    if t.lstrip("-").isdigit() and len(t) < 14:
        r = db.execute("SELECT user_id FROM users WHERE user_id=?", (int(t),)).fetchone()
        if r:
            return r[0]
    like = t.lstrip("@").lower()
    for sql, arg in (("SELECT user_id FROM users WHERE username=?", like),
                     ("SELECT user_id FROM profiles WHERE nick_lc=?", like),
                     ("SELECT user_id FROM profiles WHERE email=?", t.lower()),
                     ("SELECT user_id FROM profiles WHERE phone=? OR phone=?", t)):
        args = (arg, "+" + t.lstrip("+")) if "phone" in sql else (arg,)
        r = db.execute(sql, args).fetchone()
        if r:
            return r[0]
    r = db.execute("SELECT user_id FROM users WHERE first_name LIKE ? LIMIT 1", (f"%{t}%",)).fetchone()
    return r[0] if r else None


@app.post("/api/admin/db/user")
async def dbv_user(req: Request):
    body, _ = await body_owner(req)
    with db_lock:
        uid = _dbv_find_user_nolock(str(body.get("target", "")))
        if uid is None:
            return JSONResponse({"error": "Игрок не найден (ID, @username, ник, почта или телефон)"}, status_code=404)

        def one(sql, *a):
            r = db.execute(sql, a)
            names = [d[0] for d in r.description]
            row = r.fetchone()
            return dict(zip(names, row)) if row else None

        def many(sql, *a):
            r = db.execute(sql, a)
            names = [d[0] for d in r.description]
            return [dict(zip(names, x)) for x in r.fetchall()]

        u = one("SELECT * FROM users WHERE user_id=?", uid) or {"user_id": uid}
        card = {
            "id": uid,
            "user": u,
            "profile": one("SELECT nickname, avatar, email, email_ok, phone, phone_ok, adult, reg_ts, created, reg_ip, reg_city FROM profiles WHERE user_id=?", uid),
            "balance": get_balance(uid),
            "wager": one("SELECT left, bonus, exp FROM wager WHERE user_id=?", uid),
            "daily": one("SELECT streak, last_day, claims FROM daily WHERE user_id=?", uid),
            "banned": is_banned(uid),
            "referrer": one("SELECT referrer_id, ts, rewarded FROM referrals WHERE user_id=?", uid),
            "invited": db.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (uid,)).fetchone()[0],
            "deposits": many("SELECT id, ts, amount, status FROM deposits WHERE user_id=? ORDER BY ts DESC LIMIT 20", uid),
            "withdrawals": many("SELECT id, ts, coins, usdt, wallet, status, reason FROM withdrawals WHERE user_id=? ORDER BY ts DESC LIMIT 20", uid),
            "tx": many("SELECT ts, delta, reason FROM tx WHERE user_id=? ORDER BY ts DESC LIMIT 40", uid),
            "link": (f"https://t.me/{u['username']}" if u.get("username") else f"tg://user?id={uid}"),
        }
    return card


# ---------- Регулятор удачи (только владелец) ----------
def _luck_rows():
    rows = db.execute(
        "SELECT l.scope, l.level, l.until, u.first_name, u.username FROM luck l "
        "LEFT JOIN users u ON ('u:' || u.user_id)=l.scope WHERE l.until IS NULL OR l.until>? ORDER BY l.scope",
        (time.time(),),
    ).fetchall()
    return [{"scope": a, "level": b, "level_name": LUCK_NAMES[b], "until": c,
             "name": (d or "") + (" @" + e if e else "")} for a, b, c, d, e in rows]


@app.post("/api/admin/luck")
async def luck_state(req: Request):
    await body_owner(req)
    with db_lock:
        db.execute("DELETE FROM luck WHERE until IS NOT NULL AND until<=?", (time.time(),))
        db.commit()
        return {"levels": LUCK_NAMES, "items": _luck_rows()}


@app.post("/api/admin/luck/set")
async def luck_set(req: Request):
    body, _ = await body_owner(req)
    try:
        level = int(body.get("level"))
        minutes = int(body.get("minutes") or 0)
    except (TypeError, ValueError):
        return JSONResponse({"error": "Некорректные значения"}, status_code=400)
    if not 0 <= level < len(LUCK_NAMES) or not 0 <= minutes <= 60 * 24 * 30:
        return JSONResponse({"error": "Уровень 0–2, время до 30 суток (0 = пока не отключите)"}, status_code=400)
    target = str(body.get("target", "")).strip()
    with db_lock:
        if target:
            row = resolve_target(target)
            if not row:
                return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
            scope, name = f"u:{row[0]}", row[1] or str(row[0])
        else:
            scope, name = "global", "все игроки"
        if level == 0:
            db.execute("DELETE FROM luck WHERE scope=?", (scope,))
        else:
            until = time.time() + minutes * 60 if minutes else None
            db.execute("INSERT OR REPLACE INTO luck VALUES(?,?,?)", (scope, level, until))
        db.commit()
        return {"ok": True, "name": name, "level": level, "level_name": LUCK_NAMES[level], "items": _luck_rows()}


@app.post("/api/admin/admins")
async def admins_list(req: Request):
    await body_owner(req)
    with db_lock:
        rows = db.execute("SELECT a.user_id, u.first_name, u.username FROM admins a "
                          "LEFT JOIN users u ON u.user_id=a.user_id ORDER BY a.rowid").fetchall()
    return {"items": [{"id": a, "name": b or "", "username": c or ""} for a, b, c in rows]}


@app.post("/api/admin/admins/add")
async def admins_add(req: Request):
    body, _ = await body_owner(req)
    with db_lock:
        row = resolve_target(body.get("target", ""))
        if not row:
            return JSONResponse({"error": "Пользователь не найден (он должен хотя бы раз открыть бота)"}, status_code=404)
        if row[0] == OWNER_ID:
            return JSONResponse({"error": "Это вы 🙂 — вы и так главный админ"}, status_code=400)
        db.execute("INSERT OR IGNORE INTO admins VALUES(?)", (row[0],))
        db.commit()
    await tg("sendMessage", chat_id=row[0],
             text="🛠 Вам выдан доступ к админ-панели. Закройте мини-приложение и откройте заново — появится вкладка «Админ».")
    return {"ok": True, "name": row[1] or str(row[0])}


@app.post("/api/admin/admins/remove")
async def admins_remove(req: Request):
    body, _ = await body_owner(req)
    with db_lock:
        row = resolve_target(body.get("target", ""))
        if not row:
            return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
        db.execute("DELETE FROM admins WHERE user_id=?", (row[0],))
        db.commit()
    await tg("sendMessage", chat_id=row[0], text="Доступ к админ-панели отозван.")
    return {"ok": True, "name": row[1] or str(row[0])}


# ---------- Копия базы (команда /backup, только владелец) ----------
async def send_backup(chat_id: int):
    tmp = os.path.join(tempfile.gettempdir(), "bot-backup.db")
    with db_lock:
        dst = sqlite3.connect(tmp)
        db.backup(dst)
        dst.close()
    with open(tmp, "rb") as f:
        data = f.read()
    async with httpx.AsyncClient(timeout=60) as c:
        await c.post(f"{API}/sendDocument", data={"chat_id": chat_id, "caption": "💾 Копия базы (балансы, заявки, история)"},
                     files={"document": ("bot-backup.db", data)})
    os.remove(tmp)


# ---------- Касса: вывод средств ----------
WD_STATUS = {"pending": "⏳ Ожидает решения", "approved": "✅ Одобрено", "rejected": "❌ Отклонено", "frozen": "🧊 Заморожено"}


def wd_card_nolock(wd_id: int):
    """Текст карточки заявки для админа. Вызывать под db_lock."""
    r = db.execute(
        "SELECT w.user_id, w.coins, w.usdt, w.wallet, w.status, w.reason, u.first_name, u.username "
        "FROM withdrawals w LEFT JOIN users u ON u.user_id=w.user_id WHERE w.id=?", (wd_id,)
    ).fetchone()
    if not r:
        return None
    uid, coins, usdt, wallet, status, reason, fn, un = r
    who = f"{html.escape(fn or '—')} @{html.escape(un or '—')} (id {uid})"
    text = (f"💸 <b>Запрос на вывод #{wd_id}</b>\nИгрок: {who}\n"
            f"Сумма: {coins} {CURRENCY} = <b>{usdt} USDT</b> ({DEPOSIT_NETWORK})\n"
            f"Кошелёк: <code>{html.escape(wallet)}</code>\n\nСтатус: {WD_STATUS.get(status, status)}")
    if reason:
        text += f"\nПричина: {html.escape(reason)}"
    return text, status


def wd_kb(status: str, wd_id: int) -> dict:
    ok = {"text": "✅ Одобрить", "callback_data": f"wd:ok:{wd_id}"}
    no = {"text": "❌ Отклонить", "callback_data": f"wd:no:{wd_id}"}
    fr = {"text": "🧊 Заморозить", "callback_data": f"wd:fr:{wd_id}"}
    if status == "pending":
        return {"inline_keyboard": [[ok, no, fr]]}
    if status == "frozen":
        return {"inline_keyboard": [[ok, no]]}
    return {"inline_keyboard": []}


async def wd_resolve(wd_id: int, action: str, reason: str = "", chat_id=None, msg_id=None):
    """action: approve | reject | freeze. Возвращает (ok, текст для админа)."""
    with db_lock:
        row = db.execute("SELECT user_id, coins, usdt, status FROM withdrawals WHERE id=?", (wd_id,)).fetchone()
        if not row:
            return False, "Заявка не найдена"
        uid, coins, usdt, status = row
        allowed = {"approve": ("pending", "frozen"), "reject": ("pending", "frozen"), "freeze": ("pending",)}[action]
        if status not in allowed:
            return False, f"Заявка #{wd_id} уже обработана: {WD_STATUS.get(status, status)}"
        new = {"approve": "approved", "reject": "rejected", "freeze": "frozen"}[action]
        db.execute("UPDATE withdrawals SET status=?, reason=? WHERE id=?", (new, reason or None, wd_id))
        if action == "reject":  # монеты были заморожены при создании заявки — возвращаем
            add_balance(uid, coins, f"withdraw refund #{wd_id}")
        db.commit()
        card = wd_card_nolock(wd_id)
    if action == "approve":
        note = f"✅ Вывод #{wd_id} одобрен: {usdt} USDT ({coins} {CURRENCY}) отправляются на ваш кошелёк."
    elif action == "reject":
        note = (f"❌ Вывод #{wd_id} отклонён.\nПричина: {reason}\n"
                f"Монеты ({coins} {CURRENCY}) возвращены на ваш баланс.")
    else:
        note = f"🧊 Вывод #{wd_id} заморожен. Напишите нам прямо в этот чат, чтобы уточнить детали."
    await tg("sendMessage", chat_id=uid, text=note)
    if chat_id and msg_id and card:
        await tg("editMessageText", chat_id=chat_id, message_id=msg_id, text=card[0], parse_mode="HTML",
                 reply_markup=wd_kb(card[1], wd_id))
    return True, f"Заявка #{wd_id}: {WD_STATUS[new]}"


@app.post("/api/withdraw/create")
async def withdraw_create(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        coins = int(body.get("coins"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "Введите количество монет — целое число"}, status_code=400)
    wallet = str(body.get("wallet", "")).strip()
    if coins < MIN_WITHDRAW or coins > MAX_BET:
        return JSONResponse({"error": f"Минимум для вывода — {MIN_WITHDRAW} монет"}, status_code=400)
    if not WALLET_RE.match(wallet):
        return JSONResponse({"error": "Неверный адрес TRC20 (начинается с T, 34 символа)"}, status_code=400)
    with db_lock:
        if uid != OWNER_ID and not reg_done(reg_refresh(uid)):
            return JSONResponse({"error": "Для вывода завершите регистрацию в разделе «Профиль»"}, status_code=403)
        wager_expire_nolock(uid)      # сначала сжигаем просроченный бонус, потом проверяем баланс
        open_n = db.execute("SELECT COUNT(*) FROM withdrawals WHERE user_id=? AND status IN ('pending','frozen')",
                            (uid,)).fetchone()[0]
        if open_n >= 3:
            return JSONResponse({"error": "У вас уже есть необработанные заявки на вывод"}, status_code=429)
        bal = get_balance(uid)
        if coins > bal:
            return JSONResponse({"error": "Недостаточно монет", "balance": bal}, status_code=400)
        wl = wager_left(uid)
        if wl > 0:
            return JSONResponse({"error": f"Сначала отыграйте бонус: осталось поставить {wl} {CURRENCY} "
                                          f"(вейджер x{WAGER_MULT}, срок — {WAGER_TTL // 3600} ч)", "wager_left": wl}, status_code=400)
        usdt = usdt_str(coins)
        cur = db.execute("INSERT INTO withdrawals(user_id, ts, coins, usdt, wallet, status) VALUES(?,?,?,?,?,'pending')",
                         (uid, time.time(), coins, usdt, wallet))
        wd_id = cur.lastrowid
        new_bal = add_balance(uid, -coins, f"withdraw #{wd_id}")  # монеты замораживаются до решения админа
        card = wd_card_nolock(wd_id)
    await tg("sendMessage", chat_id=OWNER_ID, text=card[0], parse_mode="HTML", reply_markup=wd_kb("pending", wd_id))
    return {"ok": True, "id": wd_id, "coins": coins, "usdt": usdt, "balance": new_bal}


def _wager_bonus(uid: int) -> int:
    """Сколько бонусных монет спишется при отказе (не больше текущего баланса). Вызывать под db_lock."""
    row = db.execute("SELECT bonus FROM wager WHERE user_id=? AND left>0", (uid,)).fetchone()
    return min(row[0], get_balance(uid)) if row else 0


@app.post("/api/wager")
async def wager_info(req: Request):
    _, user = await body_user(req)
    with db_lock:
        left = wager_left(user["id"])
        return {"left": left, "mult": WAGER_MULT, "bonus": _wager_bonus(user["id"]),
                "ends_in": wager_ends_in(user["id"]), "ttl_hours": WAGER_TTL // 3600}


@app.post("/api/wager/cancel")
async def wager_cancel(req: Request):
    """Отказ от бонуса: бонусные монеты списываются, вейджер обнуляется — после этого можно выводить остальное."""
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        if wager_left(uid) <= 0:
            return JSONResponse({"error": "Активного бонуса нет"}, status_code=400)
        removed = _wager_bonus(uid)
        if removed:
            add_balance(uid, -removed, "bonus forfeited")
        db.execute("UPDATE wager SET left=0, bonus=0 WHERE user_id=?", (uid,))
        db.commit()
        bal = get_balance(uid)
    return {"ok": True, "removed": removed, "balance": bal}


@app.post("/api/cashier/history")
async def cashier_history(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        deps = db.execute("SELECT amount, status, ts FROM deposits WHERE user_id=? AND status IN ('claimed','done','rejected','pending','expired') "
                          "ORDER BY ts DESC LIMIT 30", (uid,)).fetchall()
        wds = db.execute("SELECT coins, usdt, status, reason, ts FROM withdrawals WHERE user_id=? ORDER BY ts DESC LIMIT 30",
                         (uid,)).fetchall()
    items = [{"kind": "deposit", "coins": a, "usdt": usdt_str(a), "status": b, "reason": "", "ts": c} for a, b, c in deps]
    items += [{"kind": "withdraw", "coins": a, "usdt": b, "status": c, "reason": d or "", "ts": e} for a, b, c, d, e in wds]
    items.sort(key=lambda x: x["ts"], reverse=True)
    return {"items": items[:40]}


async def handle_callback(cb: dict):
    cid, uid = cb["id"], cb["from"]["id"]
    if uid != OWNER_ID:
        await tg("answerCallbackQuery", callback_query_id=cid)
        return
    parts = (cb.get("data") or "").split(":")
    try:
        assert len(parts) == 3 and parts[0] == "wd"
        act, wd_id = parts[1], int(parts[2])
    except (AssertionError, ValueError):
        await tg("answerCallbackQuery", callback_query_id=cid)
        return
    m = cb.get("message") or {}
    chat_id, msg_id = (m.get("chat") or {}).get("id"), m.get("message_id")
    if act == "no":  # причину вводим отдельным сообщением
        with db_lock:
            row = db.execute("SELECT status FROM withdrawals WHERE id=?", (wd_id,)).fetchone()
            if not row or row[0] not in ("pending", "frozen"):
                busy = True
            else:
                busy = False
                db.execute("INSERT OR REPLACE INTO admin_wait VALUES(?,?,?)", (OWNER_ID, wd_id, msg_id))
                db.commit()
        if busy:
            await tg("answerCallbackQuery", callback_query_id=cid, text="Заявка уже обработана")
            return
        await tg("answerCallbackQuery", callback_query_id=cid)
        await tg("sendMessage", chat_id=chat_id,
                 text=f"✍️ Напишите причину отклонения заявки #{wd_id} — она придёт игроку.\n"
                      f"(Любая команда, например /start, отменит отклонение.)",
                 reply_markup={"force_reply": True, "input_field_placeholder": "Причина отклонения"})
        return
    action = {"ok": "approve", "fr": "freeze"}.get(act)
    if not action:
        await tg("answerCallbackQuery", callback_query_id=cid)
        return
    ok, info = await wd_resolve(wd_id, action, "", chat_id, msg_id)
    await tg("answerCallbackQuery", callback_query_id=cid, text=info[:150])


# ---------- Всплывающие сообщения от админа ----------
@app.post("/api/popups")
async def popups_get(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        rows = db.execute(
            "SELECT id, icon, title, text FROM popups WHERE (user_id IS NULL OR user_id=?) AND ts>? "
            "AND id NOT IN (SELECT popup_id FROM popup_seen WHERE user_id=?) ORDER BY id LIMIT 5",
            (uid, time.time() - POPUP_TTL, uid),
        ).fetchall()
    return {"items": [{"id": a, "icon": b, "title": c, "text": d} for a, b, c, d in rows]}


@app.post("/api/popups/seen")
async def popups_seen(req: Request):
    body, user = await body_user(req)
    ids = [i for i in (body.get("ids") or []) if isinstance(i, int)][:20]
    with db_lock:
        for i in ids:
            db.execute("INSERT OR IGNORE INTO popup_seen VALUES(?,?)", (user["id"], i))
        db.commit()
    return {"ok": True}


@app.post("/api/admin/popup")
async def admin_popup(req: Request):
    body, _ = await body_admin(req)
    text = str(body.get("text", "")).strip()
    title = str(body.get("title", "")).strip()
    icon = str(body.get("icon", "")).strip() or "📢"
    target = str(body.get("target", "")).strip()
    if not text or len(text) > 600 or len(title) > 80 or len(icon) > 8:
        return JSONResponse({"error": "Текст обязателен (до 600 символов), заголовок до 80"}, status_code=400)
    with db_lock:
        uid = None
        name = "всем"
        if target:
            row = resolve_target(target)
            if not row:
                return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
            uid, name = row[0], row[1] or str(row[0])
        db.execute("INSERT INTO popups(user_id, icon, title, text, ts) VALUES(?,?,?,?,?)",
                   (uid, icon, title, text, time.time()))
        db.commit()
    return {"ok": True, "name": name}


# ---------- Промокоды ----------
_promo_fails: dict = {}


def _promo_blocked(uid: int) -> bool:
    now = time.time()
    lst = [t for t in _promo_fails.get(uid, []) if now - t < 600]
    _promo_fails[uid] = lst
    return len(lst) >= 6          # защита от подбора кодов: 6 неудач за 10 минут


def _promo_fail(uid: int, msg: str, status: int = 404):
    _promo_fails.setdefault(uid, []).append(time.time())
    return JSONResponse({"error": msg}, status_code=status)


@app.post("/api/promo/redeem")
async def promo_redeem(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    code = str(body.get("code", "")).strip().upper()
    if _promo_blocked(uid):
        return JSONResponse({"error": "Слишком много неверных попыток. Попробуйте через 10 минут"}, status_code=429)
    if not PROMO_RE.match(code):
        return _promo_fail(uid, "Неверный промокод", 400)
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        row = db.execute("SELECT coins, spins, bet, max_uses, used, active FROM promos WHERE code=?", (code,)).fetchone()
        if not row or not row[5]:
            return _promo_fail(uid, "Промокод не найден или отключён")
        coins, spins, bet, max_uses, used, _ = row
        if used >= max_uses:
            return JSONResponse({"error": "Промокод уже активировали максимальное число раз"}, status_code=410)
        if db.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, uid)).fetchone():
            return JSONResponse({"error": "Вы уже активировали этот промокод"}, status_code=409)
        db.execute("INSERT INTO promo_uses VALUES(?,?,?)", (code, uid, time.time()))
        db.execute("UPDATE promos SET used=used+1 WHERE code=?", (code,))
        if spins:
            grant_pack(uid, "freespins", spins, bet, f"promo {code}")
        bal = add_balance(uid, coins, f"promo {code}") if coins else get_balance(uid)
        db.commit()
        packs = packs_nolock(uid)
    return {"ok": True, "coins": coins, "spins": spins, "bet": bet, "balance": bal, "packs": packs}


def _promo_rows():
    rows = db.execute("SELECT code, coins, spins, bet, max_uses, used, active, ts FROM promos ORDER BY ts DESC LIMIT 50").fetchall()
    return [{"code": a, "coins": b, "spins": c, "bet": d, "max_uses": e, "used": f, "active": bool(g), "ts": h}
            for a, b, c, d, e, f, g, h in rows]


@app.post("/api/admin/promo/list")
async def admin_promo_list(req: Request):
    await body_admin(req)
    with db_lock:
        return {"items": _promo_rows()}


@app.post("/api/admin/promo/create")
async def admin_promo_create(req: Request):
    body, user = await body_admin(req)

    def num(k):
        try:
            return int(body.get(k) or 0)
        except (TypeError, ValueError):
            return None
    coins, spins, bet, uses = num("coins"), num("spins"), num("bet"), num("max_uses")
    err = lambda m: JSONResponse({"error": m}, status_code=400)
    if None in (coins, spins, bet, uses):
        return err("Введите числа")
    if not 0 <= coins <= MAX_BET:
        return err("Монеты: от 0 до 1 000 000 000")
    if not 0 <= spins <= 100_000:
        return err("Фриспины: от 0 до 100 000")
    if coins == 0 and spins == 0:
        return err("Укажите монеты и/или фриспины")
    if spins > 0 and not PROMO_MIN_BET <= bet <= 1_000_000:
        return err(f"Ставка за спин: от {PROMO_MIN_BET} до 1 000 000 🪙")
    if spins == 0:
        bet = 0
    if not 1 <= uses <= 1_000_000:
        return err("Количество активаций: от 1 до 1 000 000")
    code = str(body.get("code", "")).strip().upper()
    if code and not PROMO_RE.match(code):
        return err("Код: 3–20 символов, латиница, цифры, - и _")
    with db_lock:
        if code:
            if db.execute("SELECT 1 FROM promos WHERE code=?", (code,)).fetchone():
                return JSONResponse({"error": "Такой код уже существует"}, status_code=409)
        else:
            alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
            while True:
                code = "".join(secrets.choice(alphabet) for _ in range(8))
                if not db.execute("SELECT 1 FROM promos WHERE code=?", (code,)).fetchone():
                    break
        db.execute("INSERT INTO promos(code, coins, spins, bet, max_uses, used, active, created_by, ts) VALUES(?,?,?,?,?,0,1,?,?)",
                   (code, coins, spins, bet, uses, user["id"], time.time()))
        db.commit()
        return {"ok": True, "code": code, "items": _promo_rows()}


@app.post("/api/admin/promo/toggle")
async def admin_promo_toggle(req: Request):
    body, _ = await body_admin(req)
    code = str(body.get("code", "")).strip().upper()
    with db_lock:
        cur = db.execute("UPDATE promos SET active=? WHERE code=?", (1 if body.get("active") else 0, code))
        db.commit()
        if cur.rowcount == 0:
            return JSONResponse({"error": "Промокод не найден"}, status_code=404)
        return {"ok": True, "items": _promo_rows()}


# ---------- Реферальная программа ----------
@app.post("/api/ref/info")
async def ref_info(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    bot = await ensure_bot_username()
    with db_lock:
        rows = db.execute(
            "SELECT u.first_name, r.ts, r.rewarded FROM referrals r LEFT JOIN users u ON u.user_id=r.user_id "
            "WHERE r.referrer_id=? ORDER BY r.ts DESC LIMIT 50", (uid,)).fetchall()
        total = db.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (uid,)).fetchone()[0]
        paid = db.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id=? AND rewarded=1", (uid,)).fetchone()[0]
    return {
        "link": f"https://t.me/{bot}?start=ref_{uid}" if bot else "",
        "invited": total, "deposited": paid,
        "earned_usdt": paid * REF_BONUS_USDT, "earned_coins": paid * REF_BONUS_COINS,
        "bonus_usdt": REF_BONUS_USDT, "min_usdt": REF_MIN_USDT,
        "friends": [{"name": n or "Игрок", "ts": t, "paid": bool(r)} for n, t, r in rows],
    }


async def register_referral(uid: int, ref_id: int, u: dict):
    """Привязываем нового игрока к пригласившему (только для тех, кто впервые открыл бота)."""
    if ref_id == uid:
        return
    with db_lock:
        if not db.execute("SELECT 1 FROM users WHERE user_id=?", (ref_id,)).fetchone():
            return
        if db.execute("SELECT 1 FROM referrals WHERE user_id=?", (uid,)).fetchone():
            return
        db.execute("INSERT INTO referrals(user_id, referrer_id, ts) VALUES(?,?,?)", (uid, ref_id, time.time()))
        db.commit()
    await tg("sendMessage", chat_id=ref_id,
             text=f"👥 По вашей ссылке пришёл новый игрок: {u.get('first_name') or 'друг'}.\n"
                  f"Когда он пополнит счёт от {REF_MIN_USDT} USDT, вы получите {REF_BONUS_USDT} USDT.")


# =====================================================================
#  РЕГИСТРАЦИЯ · ПРОФИЛЬ · ЕЖЕДНЕВНЫЕ НАГРАДЫ · ВИДЕО-ПОКЕР · МИННОЕ ПОЛЕ
# =====================================================================

# ---- ежедневные награды ----
DAILY_TZ = int(os.environ.get("DAILY_TZ_OFFSET") or 3)           # «игровой день» меняется в полночь по этому поясу (часов от UTC; 3 = Москва)
DAILY_REWARDS = [10, 20, 30, 50, 75, 100, 150, 250, 400, 1000]    # монет за 1-й … 10-й день подряд; дни 1–9 — с отыгрышем, 10-й — 1000 БЕЗ отыгрыша
DAILY_DAYS = len(DAILY_REWARDS)

# ---- регистрация ----
REQUIRE_REG_WITHDRAW = os.environ.get("REQUIRE_REG_WITHDRAW") == "1"   # 1 = выводить могут только зарегистрированные
NICK_RE = re.compile(r"^\w[\w .\-]{1,14}\w$")                      # 3–16 символов: буквы, цифры, _ . - и пробел
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,200}\.[A-Za-z]{2,24}$")
AVATARS = ["🙂", "😎", "🤠", "🐶", "🐱", "🦊", "🐼", "🦁", "🐸", "🦄", "🐲", "👑", "🎩", "🍀", "💎", "🎰"]
EMAIL_CODE_TTL = 600         # код из письма действует 10 минут
RESEND_KEY = (os.environ.get("RESEND_API_KEY") or "").strip()      # вариант 1: Resend (работает по HTTPS, подходит для Railway)
SMTP_HOST = (os.environ.get("SMTP_HOST") or "").strip()            # вариант 2: обычный SMTP
SMTP_PORT = int(os.environ.get("SMTP_PORT") or 587)
SMTP_USER = (os.environ.get("SMTP_USER") or "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS") or ""
SMTP_SSL = os.environ.get("SMTP_SSL") == "1"                       # 1 = SSL с самого начала (обычно порт 465)
EMAIL_FROM = (os.environ.get("EMAIL_FROM") or SMTP_USER or "").strip()


def mail_enabled() -> bool:
    return bool(EMAIL_FROM and (RESEND_KEY or SMTP_HOST))


def _smtp_send(to: str, subject: str, text: str):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = EMAIL_FROM, to, subject
    msg.set_content(text)
    if SMTP_SSL:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.starttls()
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)


async def send_email(to: str, subject: str, text: str) -> bool:
    try:
        if RESEND_KEY:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {RESEND_KEY}"},
                                 json={"from": EMAIL_FROM, "to": [to], "subject": subject, "text": text})
            if r.status_code >= 300:
                print("resend error:", r.status_code, r.text[:300])
            return r.status_code < 300
        if SMTP_HOST:
            await asyncio.to_thread(_smtp_send, to, subject, text)
            return True
    except Exception as e:
        print("email error:", repr(e))
    return False


# ---------- профиль ----------
PROF_COLS = ("nickname", "avatar", "email", "email_ok", "phone", "phone_ok", "adult", "reg_ts", "created")


def prof_get(uid: int, create: bool = True) -> dict:
    """Вызывать под db_lock."""
    if create:
        db.execute("INSERT OR IGNORE INTO profiles(user_id, avatar, created) VALUES(?,?,?)", (uid, AVATARS[0], time.time()))
    row = db.execute(f"SELECT {','.join(PROF_COLS)} FROM profiles WHERE user_id=?", (uid,)).fetchone()
    if not row:
        return {c: None for c in PROF_COLS} | {"avatar": AVATARS[0], "email_ok": 0, "phone_ok": 0, "adult": 0}
    return dict(zip(PROF_COLS, row))


def reg_done(p: dict) -> bool:
    """Регистрация завершена: ник + 18+ + подтверждённый телефон + почта."""
    return bool(p["nickname"] and p["adult"] and p["phone_ok"] and p["email"])


def reg_refresh(uid: int) -> dict:
    """Вызывать под db_lock. Отмечает момент завершения регистрации."""
    p = prof_get(uid)
    if reg_done(p) and not p["reg_ts"]:
        p["reg_ts"] = time.time()
        ip = _ip_cache.get(uid)
        db.execute("UPDATE profiles SET reg_ts=?, reg_ip=? WHERE user_id=?", (p["reg_ts"], ip, uid))   # IP пишем сразу
        if ip:
            try:
                asyncio.get_running_loop().create_task(geo_fill(uid, ip))   # город определяем фоном
            except RuntimeError:
                pass
    db.commit()
    return p


def mask_phone(ph) -> str:
    return (ph[:2] + "•" * max(0, len(ph) - 6) + ph[-4:]) if ph else ""


def mask_email(e) -> str:
    name, _, dom = (e or "").partition("@")
    return (name[:1] + "•••@" + dom) if e else ""


def _mail_hash(uid: int, email: str, code: str) -> str:
    return hmac.new(BOT_TOKEN.encode(), f"{uid}:{email}:{code}".encode(), hashlib.sha256).hexdigest()


_WIN_SQL = ("(reason='coin win' OR reason='shell win' OR reason LIKE '%slot %win%' "
            "OR reason IN ('bj win','bj golden','bj blackjack','ttt win','vp win','mines cashout','twist win'))")
_ROUND_SQL = ("(reason IN ('bj bet','ttt bet','vp bet','mines bet','twist bet') OR reason LIKE 'coin %' "
              "OR reason LIKE 'shell %' OR reason LIKE '%slot %')")


def profile_payload(uid: int) -> dict:
    """Вызывать под db_lock."""
    p = reg_refresh(uid)
    rounds, wins, best, first = db.execute(
        f"SELECT SUM(CASE WHEN {_ROUND_SQL} THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN delta>0 AND {_WIN_SQL} THEN 1 ELSE 0 END), "
        f"MAX(CASE WHEN delta>0 AND {_WIN_SQL} THEN delta ELSE 0 END), MIN(ts) FROM tx WHERE user_id=?", (uid,)).fetchone()
    invited = db.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (uid,)).fetchone()[0]
    d = daily_state_nolock(uid)
    pend = db.execute("SELECT email, sent FROM email_codes WHERE user_id=? AND exp>?", (uid, time.time())).fetchone()
    return {
        "id": uid, "nickname": p["nickname"] or "", "avatar": p["avatar"], "adult": bool(p["adult"]),
        "phone_ok": bool(p["phone_ok"]), "phone": mask_phone(p["phone"]) if p["phone_ok"] else "",
        "email": mask_email(p["email"]), "email_ok": p["email_ok"], "mail_enabled": mail_enabled(),
        "pending_email": pend[0] if pend else "", "registered": reg_done(p),
        "avatars": AVATARS, "balance": get_balance(uid),
        "rounds": rounds or 0, "wins": wins or 0, "best_win": best or 0, "invited": invited,
        "streak": d["streak"], "claims": d["claims"],
        "since": min([t for t in (first, p["created"]) if t] or [time.time()]),
    }


@app.post("/api/profile")
async def profile_get(req: Request):
    _, user = await body_user(req)
    with db_lock:
        return profile_payload(user["id"])


@app.post("/api/profile/save")
async def profile_save(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    nick = re.sub(r"\s+", " ", str(body.get("nickname", "")).strip())
    if not NICK_RE.match(nick):
        return JSONResponse({"error": "Ник: 3–16 символов — буквы, цифры, пробел, _ . -"}, status_code=400)
    if not body.get("adult"):
        return JSONResponse({"error": "Нужно подтвердить, что вам исполнилось 18 лет"}, status_code=400)
    with db_lock:
        p = reg_refresh(uid)
        if p["nickname"] and reg_done(p):
            return JSONResponse({"error": "Ник нельзя изменить после регистрации — напишите в поддержку"}, status_code=409)
        try:
            db.execute("UPDATE profiles SET nickname=?, nick_lc=?, adult=1 WHERE user_id=?", (nick, nick.lower(), uid))
        except sqlite3.IntegrityError:
            return JSONResponse({"error": "Этот ник уже занят — выберите другой"}, status_code=409)
        reg_refresh(uid)
        return profile_payload(uid)


@app.post("/api/profile/avatar")
async def profile_avatar(req: Request):
    body, user = await body_user(req)
    av = body.get("avatar")
    if av not in AVATARS:
        return JSONResponse({"error": "bad_avatar"}, status_code=400)
    with db_lock:
        prof_get(user["id"])
        db.execute("UPDATE profiles SET avatar=? WHERE user_id=?", (av, user["id"]))
        db.commit()
        return profile_payload(user["id"])


@app.post("/api/profile/phone/ask")
async def profile_phone_ask(req: Request):
    """Запасной путь для старых клиентов Telegram: отправляем в чат кнопку «Поделиться номером»."""
    _, user = await body_user(req)
    with db_lock:
        if prof_get(user["id"])["phone_ok"]:
            return {"ok": True, "already": True}
    await tg("sendMessage", chat_id=user["id"],
             text="📱 Нажмите кнопку ниже, чтобы подтвердить номер телефона.\nНомер нужен только для защиты аккаунта и бонусов.",
             reply_markup={"keyboard": [[{"text": "📱 Поделиться номером", "request_contact": True}]],
                           "resize_keyboard": True, "one_time_keyboard": True})
    return {"ok": True}


@app.post("/api/profile/email/send")
async def profile_email_send(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    email = str(body.get("email", "")).strip().lower()
    if len(email) > 254 or not EMAIL_RE.match(email):
        return JSONResponse({"error": "Введите корректный адрес почты"}, status_code=400)
    with db_lock:
        p = reg_refresh(uid)
        if p["email"]:
            return JSONResponse({"error": "Почта уже привязана"}, status_code=409)
        if db.execute("SELECT 1 FROM profiles WHERE email=? AND user_id!=?", (email, uid)).fetchone():
            return JSONResponse({"error": "Эта почта уже привязана к другому аккаунту"}, status_code=409)
        if not mail_enabled():   # почтовый сервис не подключён — сохраняем адрес без подтверждения
            db.execute("UPDATE profiles SET email=?, email_ok=2 WHERE user_id=?", (email, uid))
            reg_refresh(uid)
            return {"ok": True, "direct": True, "profile": profile_payload(uid)}
        now = time.time()
        row = db.execute("SELECT sent, cnt, win FROM email_codes WHERE user_id=?", (uid,)).fetchone()
        cnt, win = 0, now
        if row:
            if now - row[0] < 60:
                return JSONResponse({"error": f"Повторная отправка через {int(60 - (now - row[0])) + 1} с"}, status_code=429)
            cnt, win = (row[1], row[2]) if now - row[2] <= 3600 else (0, now)
            if cnt >= 5:
                return JSONResponse({"error": "Слишком много писем — попробуйте через час"}, status_code=429)
        code = f"{secrets.randbelow(10 ** 6):06d}"
        db.execute("INSERT OR REPLACE INTO email_codes(user_id, email, code_hash, exp, tries, sent, cnt, win) VALUES(?,?,?,?,?,?,?,?)",
                   (uid, email, _mail_hash(uid, email, code), now + EMAIL_CODE_TTL, 0, now, cnt + 1, win))
        db.commit()
    ok = await send_email(email, f"Код подтверждения: {code}",
                          f"Ваш код подтверждения: {code}\n\nОн действует {EMAIL_CODE_TTL // 60} минут. "
                          "Если вы не запрашивали код — просто проигнорируйте это письмо.")
    if not ok:
        return JSONResponse({"error": "Не удалось отправить письмо — проверьте адрес или попробуйте позже"}, status_code=502)
    return {"ok": True, "direct": False, "ttl": EMAIL_CODE_TTL}


@app.post("/api/profile/email/verify")
async def profile_email_verify(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    code = re.sub(r"\D", "", str(body.get("code", "")))
    if len(code) != 6:
        return JSONResponse({"error": "Введите 6 цифр из письма"}, status_code=400)
    with db_lock:
        row = db.execute("SELECT email, code_hash, exp, tries FROM email_codes WHERE user_id=?", (uid,)).fetchone()
        if not row:
            return JSONResponse({"error": "Сначала запросите код"}, status_code=400)
        email, h, exp, tries = row
        if time.time() > exp:
            return JSONResponse({"error": "Код истёк — запросите новый"}, status_code=400)
        if tries >= 5:
            return JSONResponse({"error": "Слишком много неверных попыток — запросите новый код"}, status_code=429)
        if not hmac.compare_digest(h, _mail_hash(uid, email, code)):
            db.execute("UPDATE email_codes SET tries=tries+1 WHERE user_id=?", (uid,))
            db.commit()
            return JSONResponse({"error": f"Неверный код (осталось попыток: {max(0, 4 - tries)})"}, status_code=400)
        try:
            db.execute("UPDATE profiles SET email=?, email_ok=1 WHERE user_id=?", (email, uid))
        except sqlite3.IntegrityError:
            return JSONResponse({"error": "Эта почта уже привязана к другому аккаунту"}, status_code=409)
        db.execute("DELETE FROM email_codes WHERE user_id=?", (uid,))
        reg_refresh(uid)
        return {"ok": True, "profile": profile_payload(uid)}


async def handle_contact(msg: dict, contact: dict):
    """Игрок поделился номером (кнопка в чате или Telegram.WebApp.requestContact)."""
    uid, chat_id = msg["from"]["id"], msg["chat"]["id"]
    menu = {"keyboard": [[{"text": MENU_BTN}]], "resize_keyboard": True, "is_persistent": True}   # заодно убираем кнопку «Поделиться»
    if contact.get("user_id") != uid:
        await tg("sendMessage", chat_id=chat_id, text="⚠️ Нужно отправить именно свой номер — нажмите «📱 Поделиться номером».")
        return
    digits = re.sub(r"\D", "", str(contact.get("phone_number", "")))
    if not 8 <= len(digits) <= 15:
        await tg("sendMessage", chat_id=chat_id, text="⚠️ Не удалось распознать номер. Попробуйте ещё раз.", reply_markup=menu)
        return
    phone = "+" + digits
    with db_lock:
        p = prof_get(uid)
        if p["phone_ok"]:
            text = "✅ Номер уже подтверждён. Возвращайтесь в приложение — «Профиль»."
        else:
            try:
                db.execute("UPDATE profiles SET phone=?, phone_ok=1 WHERE user_id=?", (phone, uid))
                reg_refresh(uid)
                text = "✅ Номер подтверждён! Возвращайтесь в приложение и завершите регистрацию в разделе «Профиль»."
            except sqlite3.IntegrityError:
                text = ("⚠️ Этот номер уже привязан к другому аккаунту. "
                        "Если это ошибка — напишите сюда, мы разберёмся.")
    await tg("sendMessage", chat_id=chat_id, text=text, reply_markup=menu)


# ---------- ежедневные награды ----------
def day_no() -> int:
    return (int(time.time()) + DAILY_TZ * 3600) // 86400


def secs_to_next_day() -> int:
    return 86400 - (int(time.time()) + DAILY_TZ * 3600) % 86400


def daily_state_nolock(uid: int) -> dict:
    """Состояние серии. Вызывать под db_lock."""
    row = db.execute("SELECT streak, last_day, claims FROM daily WHERE user_id=?", (uid,)).fetchone()
    streak, last, claims = row if row else (0, None, 0)
    today = day_no()
    broken = False
    if last == today:
        cur, can = streak, False            # сегодня уже забрали
    elif last == today - 1 and streak < DAILY_DAYS:
        cur, can = streak, True             # серия продолжается
    else:
        cur, can = 0, True                  # серия прервана или цикл из 10 дней пройден — заново с 1-го дня
        broken = last is not None and last < today - 1 and streak > 0
    return {"streak": cur, "can_claim": can, "day": cur + 1 if can else None, "broken": broken,
            "next_in": secs_to_next_day(), "claims": claims, "rewards": DAILY_REWARDS, "wager_mult": WAGER_MULT, "no_wager_day": DAILY_DAYS,
            "registered": reg_done(prof_get(uid, create=False))}


@app.post("/api/daily/state")
async def daily_state(req: Request):
    _, user = await body_user(req)
    with db_lock:
        return daily_state_nolock(user["id"])


@app.post("/api/daily/claim")
async def daily_claim(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        if not reg_done(reg_refresh(uid)):          # награды только для завершивших регистрацию (защита от мультиаккаунтов)
            return JSONResponse({"error": "not_registered"}, status_code=403)
        st = daily_state_nolock(uid)
        if not st["can_claim"]:
            return JSONResponse({"error": "already", "state": st}, status_code=409)
        d, today = st["day"], day_no()
        reward = DAILY_REWARDS[d - 1]
        db.execute("INSERT INTO daily(user_id, streak, last_day, claims) VALUES(?,?,?,1) "
                   "ON CONFLICT(user_id) DO UPDATE SET streak=?, last_day=?, claims=claims+1", (uid, d, today, d, today))
        if d < DAILY_DAYS:      # дни 1–9: бонус с отыгрышем («free …» -> вейджер x WAGER_MULT)
            bal = add_balance(uid, reward, f"free daily day {d}")
        else:                   # 10-й день: чистые деньги, БЕЗ отыгрыша (префикс не «free»)
            bal = add_balance(uid, reward, f"daily day {d} nowager")
        return {"ok": True, "day": d, "reward": reward, "balance": bal, "state": daily_state_nolock(uid)}


# ---------- видео-покер (Jacks or Better) ----------
VP_PAY = [("Роял-флеш", 250), ("Стрит-флеш", 50), ("Каре", 25), ("Фулл-хаус", 8), ("Флеш", 5),
          ("Стрит", 4), ("Тройка", 3), ("Две пары", 2), ("Пара валетов и выше", 1)]
VP_MULT = dict(VP_PAY)


def vp_eval(cards):
    """Название комбинации или None."""
    r = sorted(RANKS.index(c[:-1]) for c in cards)
    flush = len({c[-1] for c in cards}) == 1
    straight = len(set(r)) == 5 and (r[4] - r[0] == 4 or r == [0, 1, 2, 3, 12])
    cnt = Counter(r)
    top = sorted(cnt.values(), reverse=True)
    if flush and r == [8, 9, 10, 11, 12]:
        return "Роял-флеш"
    if flush and straight:
        return "Стрит-флеш"
    if top[0] == 4:
        return "Каре"
    if top == [3, 2]:
        return "Фулл-хаус"
    if flush:
        return "Флеш"
    if straight:
        return "Стрит"
    if top[0] == 3:
        return "Тройка"
    if top == [2, 2, 1]:
        return "Две пары"
    if top[0] == 2 and any(v == 2 and k >= 9 for k, v in cnt.items()):
        return "Пара валетов и выше"
    return None


def vp_load(uid: int):
    row = db.execute("SELECT deck, hand, bet FROM vp WHERE user_id=?", (uid,)).fetchone()
    return {"deck": json.loads(row[0]), "hand": json.loads(row[1]), "bet": row[2]} if row else None


def vp_view(uid: int, g: dict, final: bool = False, payout: int = 0, name=None) -> dict:
    return {"active": not final, "hand": g["hand"], "bet": g["bet"], "balance": get_balance(uid),
            "name": name if final else vp_eval(g["hand"]), "payout": payout, "final": final}


@app.post("/api/vp/state")
async def vp_state(req: Request):
    _, user = await body_user(req)
    with db_lock:
        g = vp_load(user["id"])
        return vp_view(user["id"], g) if g else {"active": False, "balance": get_balance(user["id"])}


@app.post("/api/vp/deal")
async def vp_deal(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        bet = int(body.get("bet"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    if bet < 1 or bet > MAX_BET:
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        if vp_load(uid):
            return JSONResponse({"error": "already_active"}, status_code=409)
        bal = get_balance(uid)
        if bet > bal:
            return JSONResponse({"error": "no_money", "balance": bal}, status_code=400)
        wager_play(uid, bet)
        add_balance(uid, -bet, "vp bet")
        deck = [r + s_ for r in RANKS for s_ in SUITS]
        secrets.SystemRandom().shuffle(deck)
        g = {"hand": deck[:5], "deck": deck[5:], "bet": bet}
        db.execute("INSERT OR REPLACE INTO vp VALUES(?,?,?,?)", (uid, json.dumps(g["deck"]), json.dumps(g["hand"]), bet))
        db.commit()
        return vp_view(uid, g)


@app.post("/api/vp/draw")
async def vp_draw(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    raw = body.get("hold")
    if not isinstance(raw, list) or any(not isinstance(i, int) or isinstance(i, bool) or not 0 <= i <= 4 for i in raw):
        return JSONResponse({"error": "bad_hold"}, status_code=400)
    hold = set(raw)
    with db_lock:
        g = vp_load(uid)
        if not g:
            return JSONResponse({"error": "no_game"}, status_code=409)
        best = None
        for t in range(luck_tries(uid)):               # режим удачи: несколько вариантов добора, берём лучший
            deck = list(g["deck"])
            if t:
                secrets.SystemRandom().shuffle(deck)
            new, k = list(g["hand"]), 0
            for i in range(5):
                if i not in hold:
                    new[i] = deck[k]
                    k += 1
            name = vp_eval(new)
            mult = VP_MULT.get(name, 0)
            if best is None or mult > best[1]:
                best = (new, mult, name)
        g["hand"], mult, name = best
        payout = g["bet"] * mult
        if payout:
            add_balance(uid, payout, "vp win")
        db.execute("DELETE FROM vp WHERE user_id=?", (uid,))
        db.commit()
        return vp_view(uid, g, final=True, payout=payout, name=name)


# ---------- минное поле ----------
MINES_CELLS = 25             # поле 5×5
MINES_EDGE = Fraction(97, 100)   # RTP 97%: множитель = честный множитель × 0.97


def mines_mult(m: int, k: int) -> Fraction:
    """Множитель после k безопасных открытий при m минах."""
    r = MINES_EDGE
    for i in range(k):
        r *= Fraction(MINES_CELLS - i, MINES_CELLS - m - i)
    return r


def mines_pay(bet: int, m: int, k: int) -> int:
    return min(int(bet * mines_mult(m, k)), bet * MAX_WIN_X)


def mines_load(uid: int):
    row = db.execute("SELECT bet, mcount, opened FROM mines WHERE user_id=?", (uid,)).fetchone()
    return {"bet": row[0], "mcount": row[1], "opened": json.loads(row[2])} if row else None


def mines_view(uid: int, g: dict, outcome=None, layout=None, hit=None, payout=0) -> dict:
    k, m, bet = len(g["opened"]), g["mcount"], g["bet"]
    return {"active": outcome is None, "bet": bet, "mines": m, "opened": g["opened"],
            "mult": round(float(mines_mult(m, k)), 2) if k else 0, "now": mines_pay(bet, m, k) if k else 0,
            "next_mult": round(float(mines_mult(m, k + 1)), 2) if k < MINES_CELLS - m else None,
            "outcome": outcome, "layout": layout, "hit": hit, "payout": payout, "balance": get_balance(uid)}


def mines_cash(uid: int, g: dict) -> dict:
    k = len(g["opened"])
    payout = mines_pay(g["bet"], g["mcount"], k)
    if payout:
        add_balance(uid, payout, "mines cashout")
    db.execute("DELETE FROM mines WHERE user_id=?", (uid,))
    db.commit()
    return mines_view(uid, g, "max" if payout >= g["bet"] * MAX_WIN_X else "cash", payout=payout)


@app.post("/api/mines/state")
async def mines_state(req: Request):
    _, user = await body_user(req)
    with db_lock:
        g = mines_load(user["id"])
        return mines_view(user["id"], g) if g else {"active": False, "balance": get_balance(user["id"])}


@app.post("/api/mines/start")
async def mines_start(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        bet, m = int(body.get("bet")), int(body.get("mines"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    if bet < 1 or bet > MAX_BET or not 1 <= m <= MINES_CELLS - 1:
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        if mines_load(uid):
            return JSONResponse({"error": "already_active"}, status_code=409)
        bal = get_balance(uid)
        if bet > bal:
            return JSONResponse({"error": "no_money", "balance": bal}, status_code=400)
        wager_play(uid, bet)
        add_balance(uid, -bet, "mines bet")
        db.execute("INSERT OR REPLACE INTO mines VALUES(?,?,?,?)", (uid, bet, m, "[]"))
        db.commit()
        return mines_view(uid, {"bet": bet, "mcount": m, "opened": []})


@app.post("/api/mines/open")
async def mines_open(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    cell = body.get("cell")
    if not isinstance(cell, int) or isinstance(cell, bool) or not 0 <= cell < MINES_CELLS:
        return JSONResponse({"error": "bad_cell"}, status_code=400)
    with db_lock:
        g = mines_load(uid)
        if not g:
            return JSONResponse({"error": "no_game"}, status_code=409)
        if cell in g["opened"]:
            return JSONResponse({"error": "already_open"}, status_code=409)
        left, m = MINES_CELLS - len(g["opened"]), g["mcount"]     # закрытых клеток и мин среди них
        # мины раскладываются «лениво»: шанс мины в клетке = m/left. Режим удачи даёт несколько попыток — мина только если выпала во всех
        is_mine = all(secrets.randbelow(left) < m for _ in range(luck_tries(uid)))
        if is_mine:
            others = [c for c in range(MINES_CELLS) if c not in g["opened"] and c != cell]
            layout = sorted([cell] + secrets.SystemRandom().sample(others, m - 1))
            db.execute("DELETE FROM mines WHERE user_id=?", (uid,))
            db.commit()
            return mines_view(uid, g, "bust", layout=layout, hit=cell)
        g["opened"].append(cell)
        if len(g["opened"]) >= MINES_CELLS - m or mines_pay(g["bet"], m, len(g["opened"])) >= g["bet"] * MAX_WIN_X:
            return mines_cash(uid, g)                             # открыты все безопасные клетки / достигнут потолок выигрыша
        db.execute("UPDATE mines SET opened=? WHERE user_id=?", (json.dumps(g["opened"]), uid))
        db.commit()
        return mines_view(uid, g)


@app.post("/api/mines/cash")
async def mines_cashout(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        g = mines_load(uid)
        if not g:
            return JSONResponse({"error": "no_game"}, status_code=409)
        if not g["opened"]:
            return JSONResponse({"error": "open_first"}, status_code=400)
        return mines_cash(uid, g)


# ---------- Твист (накопительное колесо с тремя кольцами) ----------
# Множители в десятых долях ставки. Шансы подобраны расчётом: при ИДЕАЛЬНОЙ стратегии (оптимальная остановка)
# RTP ≈ 94%, у обычного игрока ниже. Не повышайте шансы зелёных/оранжевых/фиолетовых и не снижайте «Пустоту»
# без пересчёта — игра с накоплением очень чувствительна: при void 5% RTP уже > 100%.
TW_GREEN = [16, 20, 25, 30, 40, 50, 60, 75]       # внешнее кольцо: 1.6x … 7.5x
TW_ORANGE = [25, 35, 50, 70, 100, 140, 210]       # среднее кольцо: 2.5x … 21x
TW_PURPLE = 6                                      # шагов до бонусного колеса
TW_WHEEL = [100, 150, 200, 250, 300, 400, 500]    # сектора колеса (равные шансы)
TW_JP_SMALL, TW_JP_MED = 30, 100                   # Малый / Средний джекпот (× ставка)
TW_OUT = ["green", "orange", "purple", "stone", "anchor", "void"]
TW_WEIGHTS = [250, 130, 70, 110, 382, 58]          # из 1000
TW_RANK = {"purple": 5, "orange": 4, "green": 3, "anchor": 2, "stone": 1, "void": 0}   # для режима удачи


def tw_load(uid: int):
    row = db.execute("SELECT bet, g, o, p, cash FROM twist WHERE user_id=?", (uid,)).fetchone()
    return dict(zip(("bet", "g", "o", "p", "cash"), row)) if row else None


def tw_save(uid: int, s: dict):
    db.execute("UPDATE twist SET g=?, o=?, p=?, cash=? WHERE user_id=?", (s["g"], s["o"], s["p"], s["cash"], uid))


def tw_view(uid: int, s: dict, last=None) -> dict:
    return {"active": True, "bet": s["bet"], "g": s["g"], "o": s["o"], "p": s["p"], "cash": s["cash"],
            "gl": [x / 10 for x in TW_GREEN], "ol": [x / 10 for x in TW_ORANGE], "pl": TW_PURPLE,
            "last": last, "balance": get_balance(uid)}


@app.post("/api/twist/state")
async def twist_state(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        s = tw_load(uid)
        base = {"gl": [x / 10 for x in TW_GREEN], "ol": [x / 10 for x in TW_ORANGE], "pl": TW_PURPLE}
        return tw_view(uid, s) if s else {"active": False, "balance": get_balance(uid), **base}


@app.post("/api/twist/start")
async def twist_start(req: Request):
    body, user = await body_user(req)
    uid = user["id"]
    try:
        bet = int(body.get("bet"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    if bet < 1 or bet > MAX_BET:
        return JSONResponse({"error": "bad_bet"}, status_code=400)
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        _rb = reg_block(uid)
        if _rb:
            return _rb
        if tw_load(uid):
            return JSONResponse({"error": "already_active"}, status_code=409)
        if bet > get_balance(uid):
            return JSONResponse({"error": "no_money", "balance": get_balance(uid)}, status_code=400)
        db.execute("INSERT OR REPLACE INTO twist VALUES(?,?,0,0,0,0)", (uid, bet))   # ставка списывается за каждый спин
        db.commit()
        return tw_view(uid, tw_load(uid))


@app.post("/api/twist/spin")
async def twist_spin(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        if is_banned(uid):
            return BANNED_RESP()
        s = tw_load(uid)
        if not s:
            return JSONResponse({"error": "no_game"}, status_code=409)
        bet = s["bet"]
        if bet > get_balance(uid):
            return JSONResponse({"error": "no_money", "balance": get_balance(uid)}, status_code=400)
        wager_play(uid, bet)
        add_balance(uid, -bet, "twist bet")
        rolls = random.SystemRandom().choices(TW_OUT, TW_WEIGHTS, k=luck_tries(uid))
        out = max(rolls, key=lambda r: TW_RANK[r])            # режим удачи: лучший из N бросков
        win, log, wheel = 0, [], None
        if out in ("green", "orange"):
            lad, key, jp, jp_name = (TW_GREEN, "g", TW_JP_SMALL, "Малый") if out == "green" else (TW_ORANGE, "o", TW_JP_MED, "Средний")
            i = s[key]
            if i >= len(lad):                                  # кольцо заполнено → мгновенная выплата максимума
                win += bet * lad[-1] // 10
                log.append(f"Кольцо заполнено: +{bet * lad[-1] // 10} 🪙 сразу на баланс")
            else:
                add = bet * lad[i] // 10
                s["cash"] += add
                s[key] = i + 1
                log.append(f"Шаг {i + 1}/{len(lad)}: +{add} 🪙 в Cashpot (x{lad[i] / 10:g})")
                if i + 1 == len(lad):
                    win += bet * jp
                    log.append(f"🎉 {jp_name} джекпот: +{bet * jp} 🪙!")
        elif out == "purple":
            s["p"] += 1
            log.append(f"Шаг {s['p']}/{TW_PURPLE}")
            if s["p"] >= TW_PURPLE:
                wheel = random.SystemRandom().choice(TW_WHEEL)
                win += bet * wheel
                s["p"] = 0
                log.append(f"🎡 Бонусное колесо: x{wheel} → +{bet * wheel} 🪙!")
        elif out == "stone":
            if s["g"] < len(TW_GREEN):
                s["g"] = max(0, s["g"] - 1)
            if s["o"] < len(TW_ORANGE):
                s["o"] = max(0, s["o"] - 1)
            s["p"] = max(0, s["p"] - 1)
            log.append("Каменный токен: откат на 1 шаг на незаполненных кольцах")
        elif out == "anchor":
            log.append("Тёмный камень: ставка проиграна, прогресс сохранён")
        else:
            lost = s["cash"]
            s["cash"] = s["g"] = s["o"] = s["p"] = 0
            log.append(f"Пустота: Cashpot ({lost} 🪙) и все кольца обнулены")
        win = min(win, bet * MAX_WIN_X)
        if win:
            add_balance(uid, win, "twist win")
        tw_save(uid, s)
        db.commit()
        return tw_view(uid, s, {"out": out, "win": win, "log": log, "wheel": wheel})


@app.post("/api/twist/cash")
async def twist_cash(req: Request):
    _, user = await body_user(req)
    uid = user["id"]
    with db_lock:
        s = tw_load(uid)
        if not s:
            return JSONResponse({"error": "no_game"}, status_code=409)
        payout = s["cash"]
        if payout:
            add_balance(uid, payout, "twist win")
        db.execute("DELETE FROM twist WHERE user_id=?", (uid,))     # «Чистый лист»: кольца сброшены, сессия закрыта
        db.commit()
        return {"active": False, "payout": payout, "bet": s["bet"], "balance": get_balance(uid),
                "gl": [x / 10 for x in TW_GREEN], "ol": [x / 10 for x in TW_ORANGE], "pl": TW_PURPLE}


# ---------- приветствие ----------
async def send_welcome(chat_id: int, u: dict, first_time: bool = False):
    name = html.escape((u.get("first_name") or "друг").strip() or "друг")
    play = {"inline_keyboard": [[{"text": "🎰 Играть", "web_app": {"url": BASE_URL}}]]}
    if first_time:
        text = (
            f"🎉 <b>Добро пожаловать, {name}!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Ты попал в игровой клуб, где всегда есть во что поиграть:\n\n"
            "🎰 <b>Слоты</b> — фрукты, пельмени и легендарная «Собачья банда» с бонуской\n"
            "🃏 <b>Блэкджек</b> — обыграй дилера\n"
            "🥟 <b>Пельмень или Тапок</b> — орёл и решка по-нашему\n"
            "🎯 <b>Наперстки</b> и <b>крестики-нолики</b> на монеты\n"
            "💣 <b>Минное поле</b> и ♠️ <b>Видео-покер</b>\n"
            "🎡 <b>Колесо фортуны</b> — бесплатная прокрутка каждые 12 часов\n"
            "🎁 <b>Ежедневные награды</b> — заходи каждый день, на 10-й день ждёт 1000 🪙\n\n"
            "🎁 Есть промокоды, а за приглашённых друзей — бонусы.\n\n"
            "Жми <b>«Играть»</b> и забирай свою удачу 🍀"
        )
    else:
        with db_lock:
            bal = f"{get_balance(u['id']):,}".replace(",", " ")
        text = (
            f"👋 <b>С возвращением, {name}!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"💰 Твой баланс: <b>{bal} {CURRENCY}</b>\n"
            "\nСлоты, блэкджек и колесо фортуны уже ждут — жми <b>«Играть»</b> 🎰"
        )
    await tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=play)


# ---------- вебхук бота ----------
@app.post("/webhook")
async def webhook(req: Request, x_telegram_bot_api_secret_token: str = Header(None)):
    if x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(403)
    upd = await req.json()
    if upd.get("callback_query"):
        await handle_callback(upd["callback_query"])
    elif upd.get("message"):
        await handle_message(upd["message"])
    return {"ok": True}


async def handle_message(msg: dict):
    chat_id = msg["chat"]["id"]
    uid = msg["from"]["id"]
    text = msg.get("text", "")
    was_known = True
    if msg["chat"].get("type") == "private":
        with db_lock:
            was_known = db.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone() is not None
        touch_user(msg["from"])

    # игрок поделился номером телефона (регистрация)
    if msg.get("contact") and msg["chat"].get("type") == "private":
        await handle_contact(msg, msg["contact"])
        return

    # владелец вводит причину отклонения вывода (команда отменяет ожидание)
    if uid == OWNER_ID and text:
        with db_lock:
            w = db.execute("SELECT wd_id, card_msg_id FROM admin_wait WHERE owner_id=?", (uid,)).fetchone()
            if w:
                db.execute("DELETE FROM admin_wait WHERE owner_id=?", (uid,))
                db.commit()
        if w and not text.startswith("/"):
            ok, info = await wd_resolve(w[0], "reject", text.strip()[:300], chat_id, w[1])
            await tg("sendMessage", chat_id=chat_id, text=("✅ " if ok else "⚠️ ") + info)
            return

    # владелец отвечает на пересланную обратную связь -> уходит пользователю
    if uid == OWNER_ID and msg.get("reply_to_message"):
        with db_lock:
            row = db.execute(
                "SELECT user_id FROM fb_map WHERE owner_msg_id=?",
                (msg["reply_to_message"]["message_id"],),
            ).fetchone()
        if row:
            await tg("sendMessage", chat_id=row[0], text=f"💬 Ответ:\n{text}")
            return

    if text == "/backup" and uid == OWNER_ID:
        await send_backup(chat_id)
        return

    if text.startswith("/start") or text in (MENU_BTN, OLD_FEEDBACK_BTN):
        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            payload = parts[1].strip() if len(parts) > 1 else ""
            if payload.startswith("ref_") and payload[4:].isdigit() and not was_known:
                await register_referral(uid, int(payload[4:]), msg["from"])
        await send_welcome(chat_id, msg["from"], first_time=not was_known and text.startswith("/start"))
        if text.startswith("/start") or text == OLD_FEEDBACK_BTN:   # постоянная кнопка «Главное меню» внизу (заменяет старую «Обратная связь»)
            await tg("sendMessage", chat_id=chat_id, text="Кнопка меню всегда под рукой 👇",
                     reply_markup={"keyboard": [[{"text": MENU_BTN}]], "resize_keyboard": True,
                                   "is_persistent": True})
        return

    # любое другое сообщение от игрока — это обращение в поддержку: пересылаем владельцу, он отвечает reply-ем
    if msg["chat"].get("type") == "private" and uid != OWNER_ID and text:
        u = msg["from"]
        who = f"{u.get('first_name', '')} @{u.get('username', '—')} (id {uid})"
        sent = await tg("sendMessage", chat_id=OWNER_ID, text=f"✉️ Сообщение от {who}:\n\n{text}")
        if sent.get("ok"):
            with db_lock:
                db.execute("INSERT OR REPLACE INTO fb_map VALUES(?,?)", (sent["result"]["message_id"], uid))
                db.commit()
        await tg("sendMessage", chat_id=chat_id, text="Спасибо! Сообщение передано, скоро ответим ✅",
                 reply_markup={"inline_keyboard": [[{"text": "🎰 Играть", "web_app": {"url": BASE_URL}}]]})
