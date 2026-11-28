#!/usr/bin/env python3
"""VPN-бот-раздатчик: AmneziaWG + Xray Reality.

Доступ только по промокоду. Активация заводит клиенту сразу оба протокола.
Вся навигация — нижняя reply-клавиатура, в чате всегда одно активное сообщение.
"""

import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

# ---------------------------------------------------------------- константы

AWGDIR = "/etc/amnezia/amneziawg"
IF = "awg1"
AWG_CONF = f"{AWGDIR}/{IF}.conf"
AWG_PARAMS = "/root/awg/awg1-params.env"
XRAY_CONF = "/usr/local/etc/xray/config.json"
XRAY_PARAMS = "/root/xray/params.env"
BUILD = "/root/build_allowlist.py"
DB = "/root/vpnbot/vpnbot.db"
CLIENT_MTU = 1280

DEFAULT_DAYS = 30
GRACE_DAYS = 0
WARN_DAYS = 3
CHECK_INTERVAL = 3600
ALLOWLIST_TTL = 300

BOT_TOKEN = os.environ["BOT_TOKEN"]
SUPER_ADMIN_ID = int(os.environ["SUPER_ADMIN_ID"])
SERVICE_NAME = os.environ.get("SERVICE_NAME", "VPN")
DONATE_INFO = os.environ.get("DONATE_INFO", "").strip()

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("vpnbot")

# ---------------------------------------------------------------- кнопки

B_AWG = "🛡 AmneziaWG"
B_XRAY = "🚀 Xray"
B_HELP = "📖 Инструкция"
B_TRAFFIC = "📊 Мой трафик"
B_EXTEND = "💎 Продлить"
B_DONATE = "💜 Поддержать"
B_ADMIN = "⚙️ Админ-панель"
B_BACK = "⬅️ Главное меню"

B_FULL = "💼 Всё через VPN"
B_SPLIT = "📱 РФ напрямую"

B_NEWCODE = "➕ Новый код"
B_CODES = "📋 Коды"
B_USERS = "👥 Юзеры"
B_ALLTRAF = "📈 Трафик всех"
B_BROADCAST = "📣 Рассылка"
B_SUBADMINS = "👑 Суб-админы"

B_LIFETIME = "♾️ Бессрочный"
B_LIMITED = "⏳ 30 дней"

STARS = {"⭐️50": 50, "⭐️100": 100, "⭐️250": 250, "⭐️500": 500}

# ---------------------------------------------------------------- утилиты


def now() -> int:
    return int(time.time())


def run(cmd, **kw):
    """Запуск команды, возвращает CompletedProcess. Не бросает исключений."""
    return subprocess.run(
        cmd, shell=isinstance(cmd, str), capture_output=True, text=True, **kw
    )


def read_env_file(path):
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except FileNotFoundError:
        log.error("нет файла %s", path)
    return out


def atomic_write(path, content, mode=0o600):
    """Запись через временный файл — конфиг не бьётся при сбое."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def human_bytes(n):
    n = float(n or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ПБ"


# ---------------------------------------------------------------- база


def db():
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS codes (
        code TEXT PRIMARY KEY, uses_left INTEGER, label TEXT, created INTEGER,
        plan TEXT DEFAULT 'lifetime', days INTEGER, owner INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        tg_id INTEGER PRIMARY KEY, uname TEXT, name TEXT, ip TEXT, priv TEXT,
        pub TEXT, psk TEXT, xray_uuid TEXT, mode TEXT DEFAULT 'full',
        created INTEGER, plan TEXT, expires INTEGER, active INTEGER DEFAULT 1,
        notice_stage INTEGER DEFAULT 0, issued_by INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS admins (
        tg_id INTEGER PRIMARY KEY, uname TEXT, added_by INTEGER, created INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS donations (
        tg_id INTEGER, stars INTEGER, ts INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS traffic_totals (
        pub TEXT PRIMARY KEY, total_dn INTEGER DEFAULT 0, total_up INTEGER DEFAULT 0,
        last_dn INTEGER DEFAULT 0, last_up INTEGER DEFAULT 0)""")

    # миграции для старых баз
    for table, col, decl in [
        ("codes", "plan", "TEXT DEFAULT 'lifetime'"),
        ("codes", "days", "INTEGER"),
        ("codes", "owner", "INTEGER"),
        ("users", "notice_stage", "INTEGER DEFAULT 0"),
        ("users", "issued_by", "INTEGER"),
        ("users", "xray_uuid", "TEXT"),
    ]:
        try:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError:
            pass

    conn.commit()
    conn.close()
    os.chmod(DB, 0o600)


def q1(sql, args=()):
    conn = db()
    r = conn.execute(sql, args).fetchone()
    conn.close()
    return r


def qall(sql, args=()):
    conn = db()
    r = conn.execute(sql, args).fetchall()
    conn.close()
    return r


def qx(sql, args=()):
    conn = db()
    conn.execute(sql, args)
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- роли


def is_super(uid):
    return uid == SUPER_ADMIN_ID


def is_admin(uid):
    if is_super(uid):
        return True
    return q1("SELECT 1 FROM admins WHERE tg_id=?", (uid,)) is not None


def can_see_user(admin_id, target_id):
    """Супер видит всех, суб-админ — только свою выдачу."""
    if is_super(admin_id):
        return True
    if not is_admin(admin_id):
        return False
    r = q1("SELECT issued_by FROM users WHERE tg_id=?", (target_id,))
    return bool(r) and r["issued_by"] == admin_id


def visible_users(admin_id):
    if is_super(admin_id):
        return qall("SELECT * FROM users ORDER BY created DESC")
    return qall(
        "SELECT * FROM users WHERE issued_by=? ORDER BY created DESC", (admin_id,)
    )


# ---------------------------------------------------------------- AmneziaWG


def awg_params():
    return read_env_file(AWG_PARAMS)


def parse_awg_conf():
    """Разбирает awg1.conf на заголовок [Interface] и блоки [Peer]."""
    with open(AWG_CONF) as f:
        text = f.read()
    parts = re.split(r"(?m)^\[Peer\]\s*$", text)
    header = parts[0]
    peers = [("[Peer]\n" + p.strip("\n")) for p in parts[1:]]
    return header, peers


def used_ips():
    """Занятые адреса: и в конфиге, и в БД — чтобы не выдать дубль."""
    ips = {"10.9.1.1"}
    try:
        _, peers = parse_awg_conf()
        for p in peers:
            m = re.search(r"AllowedIPs\s*=\s*([0-9.]+)/32", p)
            if m:
                ips.add(m.group(1))
    except Exception as e:
        log.error("не смог прочитать конфиг: %s", e)
    for r in qall("SELECT ip FROM users WHERE ip IS NOT NULL"):
        if r["ip"]:
            ips.add(r["ip"])
    return ips


def next_ip():
    used = used_ips()
    net = ipaddress.ip_network(awg_params().get("SUBNET", "10.9.1.0/24"))
    for host in net.hosts():
        s = str(host)
        if s not in used:
            return s
    raise RuntimeError("свободные адреса в подсети кончились")


def awg_add_peer(pub, psk, ip):
    """Добавляет peer на живой интерфейс — без рестарта, чужие сессии целы."""
    fd, pskfile = tempfile.mkstemp()
    try:
        with os.fdopen(fd, "w") as f:
            f.write(psk)
        r = run(["awg", "set", IF, "peer", pub, "preshared-key", pskfile,
                 "allowed-ips", f"{ip}/32"])
        if r.returncode != 0:
            log.error("awg set не сработал: %s", r.stderr.strip())
            return False
        return True
    finally:
        os.unlink(pskfile)


def awg_conf_add_peer(pub, psk, ip, label):
    """Дописывает [Peer] в конфиг — чтобы пережить перезагрузку."""
    with open(AWG_CONF) as f:
        text = f.read()
    block = (f"\n[Peer]\n# {label}\nPublicKey = {pub}\n"
             f"PresharedKey = {psk}\nAllowedIPs = {ip}/32\n")
    atomic_write(AWG_CONF, text.rstrip("\n") + "\n" + block)


def awg_remove_peer(pub):
    run(["awg", "set", IF, "peer", pub, "remove"])
    try:
        header, peers = parse_awg_conf()
        keep = [p for p in peers if pub not in p]
        atomic_write(AWG_CONF, header.rstrip("\n") + "\n\n" + "\n\n".join(keep) + "\n")
    except Exception as e:
        log.error("не смог убрать peer из конфига: %s", e)


# ---------------------------------------------------------------- Xray


def xray_params():
    return read_env_file(XRAY_PARAMS)


def xray_add_client(uuid, tg_id):
    with open(XRAY_CONF) as f:
        cfg = json.load(f)
    clients = cfg["inbounds"][0]["settings"].setdefault("clients", [])
    if any(c.get("id") == uuid for c in clients):
        return
    clients.append({"id": uuid, "flow": "xtls-rprx-vision", "email": f"u{tg_id}"})
    atomic_write(XRAY_CONF, json.dumps(cfg, indent=2, ensure_ascii=False))
    _fix_xray_owner()
    run(["systemctl", "restart", "xray"])


def xray_remove_client(uuid):
    try:
        with open(XRAY_CONF) as f:
            cfg = json.load(f)
        clients = cfg["inbounds"][0]["settings"].get("clients", [])
        cfg["inbounds"][0]["settings"]["clients"] = [
            c for c in clients if c.get("id") != uuid
        ]
        atomic_write(XRAY_CONF, json.dumps(cfg, indent=2, ensure_ascii=False))
        _fix_xray_owner()
        run(["systemctl", "restart", "xray"])
    except Exception as e:
        log.error("не смог убрать клиента Xray: %s", e)


def _fix_xray_owner():
    try:
        shutil.chown(XRAY_CONF, user="nobody", group="nogroup")
    except Exception:
        pass
    os.chmod(XRAY_CONF, 0o600)


def xray_link(uuid, name):
    p = xray_params()
    return (
        f"vless://{uuid}@{p.get('XRAY_HOST')}:{p.get('XRAY_PORT')}"
        f"?type=tcp&security=reality&pbk={p.get('REALITY_PUBKEY')}"
        f"&fp={p.get('XRAY_FP', 'chrome')}&sni={p.get('REALITY_SNI')}"
        f"&sid={p.get('REALITY_SHORTID')}&flow={p.get('XRAY_FLOW')}"
        f"&encryption=none#{SERVICE_NAME}-{name}"
    )


# ---------------------------------------------------------------- allowlist

_allow_cache = {"ts": 0, "value": ""}


def get_allowlist():
    # --compact: AmneziaVPN на Android падает с ошибкой импорта на строке
    # AllowedIPs из сотен сетей, поэтому мелкие префиксы схлопнуты до /16
    if now() - _allow_cache["ts"] < ALLOWLIST_TTL and _allow_cache["value"]:
        return _allow_cache["value"]
    r = run(["python3", BUILD], timeout=120)
    value = (r.stdout or "").strip()
    if not value:
        log.error("build_allowlist вернул пусто — фолбэк на 0.0.0.0/0")
        value = "0.0.0.0/0"
    _allow_cache.update(ts=now(), value=value)
    return value


# ---------------------------------------------------------------- конфиги


def build_client_conf(user_row, mode):
    p = awg_params()
    allowed = "0.0.0.0/0, ::/0" if mode == "full" else get_allowlist()
    return f"""[Interface]
Address = {user_row['ip']}/32
PrivateKey = {user_row['priv']}
DNS = 1.1.1.1, 1.0.0.1
MTU = {CLIENT_MTU}
Jc = {p.get('Jc')}
Jmin = {p.get('Jmin')}
Jmax = {p.get('Jmax')}
S1 = {p.get('S1')}
S2 = {p.get('S2')}
H1 = {p.get('H1')}
H2 = {p.get('H2')}
H3 = {p.get('H3')}
H4 = {p.get('H4')}

[Peer]
PublicKey = {p.get('SERVER_PUB')}
PresharedKey = {user_row['psk']}
Endpoint = {p.get('ENDPOINT')}:{p.get('WG_PORT')}
AllowedIPs = {allowed}
PersistentKeepalive = 12
"""


def create_profile(tg_id, uname, name, plan, days, issued_by):
    """Заводит клиенту оба протокола сразу."""
    priv = run(["awg", "genkey"]).stdout.strip()
    pub = run(f"echo '{priv}' | awg pubkey").stdout.strip()
    psk = run(["awg", "genpsk"]).stdout.strip()
    ip = next_ip()
    uuid = run(["cat", "/proc/sys/kernel/random/uuid"]).stdout.strip()

    label = f"{uname or name or tg_id}"
    awg_add_peer(pub, psk, ip)
    awg_conf_add_peer(pub, psk, ip, label)
    xray_add_client(uuid, tg_id)

    expires = None
    if plan == "limited":
        expires = now() + (days or DEFAULT_DAYS) * 86400

    qx("""INSERT OR REPLACE INTO users
          (tg_id, uname, name, ip, priv, pub, psk, xray_uuid, mode, created,
           plan, expires, active, notice_stage, issued_by)
          VALUES (?,?,?,?,?,?,?,?,'full',?,?,?,1,0,?)""",
       (tg_id, uname, name, ip, priv, pub, psk, uuid, now(), plan, expires, issued_by))
    return q1("SELECT * FROM users WHERE tg_id=?", (tg_id,))


def disable_profile(tg_id):
    u = q1("SELECT * FROM users WHERE tg_id=?", (tg_id,))
    if not u:
        return
    if u["pub"]:
        awg_remove_peer(u["pub"])
    if u["xray_uuid"]:
        xray_remove_client(u["xray_uuid"])
    qx("UPDATE users SET active=0 WHERE tg_id=?", (tg_id,))


def enable_profile(tg_id):
    u = q1("SELECT * FROM users WHERE tg_id=?", (tg_id,))
    if not u:
        return
    if u["pub"] and u["psk"] and u["ip"]:
        awg_add_peer(u["pub"], u["psk"], u["ip"])
        try:
            _, peers = parse_awg_conf()
            if not any(u["pub"] in p for p in peers):
                awg_conf_add_peer(u["pub"], u["psk"], u["ip"], u["uname"] or str(tg_id))
        except Exception:
            pass
    if u["xray_uuid"]:
        xray_add_client(u["xray_uuid"], tg_id)
    qx("UPDATE users SET active=1, notice_stage=0 WHERE tg_id=?", (tg_id,))


# ---------------------------------------------------------------- клавиатуры


def kb(rows):
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def main_kb(uid):
    u = q1("SELECT plan FROM users WHERE tg_id=?", (uid,))
    rows = [[B_AWG, B_XRAY], [B_HELP, B_TRAFFIC]]
    third = []
    if u and u["plan"] == "limited":
        third.append(B_EXTEND)
    third.append(B_DONATE)
    rows.append(third)
    if is_admin(uid):
        rows.append([B_ADMIN])
    return kb(rows)


def awg_kb():
    return kb([[B_FULL], [B_SPLIT], [B_BACK]])


def donate_kb():
    return kb([list(STARS.keys())[:2], list(STARS.keys())[2:], [B_BACK]])


def admin_kb(uid):
    rows = [[B_NEWCODE, B_CODES], [B_USERS, B_ALLTRAF], [B_BROADCAST]]
    if is_super(uid):
        rows.append([B_SUBADMINS])
    rows.append([B_BACK])
    return kb(rows)


def plan_kb():
    return kb([[B_LIFETIME, B_LIMITED], [B_BACK]])


def uses_kb():
    return kb([["1", "5"], ["10", "25"], [B_BACK]])


# ---------------------------------------------------------------- «один экран»


async def screen(update, context, text, keyboard=None, parse_mode=None):
    """В чате всегда одно активное сообщение бота."""
    chat_id = update.effective_chat.id

    # убираем сообщение пользователя (нажатие кнопки)
    try:
        if update.message:
            await update.message.delete()
    except Exception:
        pass

    prev_id = context.user_data.get("screen_id")
    prev_kb = context.user_data.get("screen_kb")
    kb_repr = str(keyboard.keyboard) if keyboard else None

    # клавиатура та же и прошлое сообщение текстовое — редактируем на месте
    if prev_id and prev_kb == kb_repr:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=prev_id, text=text, parse_mode=parse_mode
            )
            return
        except BadRequest as e:
            if "message is not modified" in str(e).lower():
                return
        except Exception:
            pass

    if prev_id:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=prev_id)
        except Exception:
            pass

    m = await context.bot.send_message(
        chat_id=chat_id, text=text, reply_markup=keyboard, parse_mode=parse_mode
    )
    context.user_data["screen_id"] = m.message_id
    context.user_data["screen_kb"] = kb_repr


# ---------------------------------------------------------------- тексты

HELP_TEXT = f"""📖 <b>Как подключиться</b>

<b>AmneziaWG</b> — файл .conf
• iPhone: AmneziaWG или AmneziaVPN (запасной — Default VPN)
• Android: AmneziaVPN
• Windows / macOS: AmneziaVPN
Открой приложение → импорт из файла → подключись.

<b>Xray</b> — ссылка vless://
• iPhone: Streisand, Happ, V2Box
• Android: v2rayNG, NekoBox
• Windows: v2rayN, Nekoray
• macOS: V2Box
Скопируй ссылку → в приложении «импорт из буфера» → подключись.

<b>Два режима AmneziaWG</b>
💼 Всё через VPN — весь трафик в туннеле.
📱 РФ напрямую — российские сайты и банки идут мимо VPN,
   заблокированное — через туннель. Быстрее и незаметнее.

Не подключается по UDP (частая беда мобильных операторов) — бери Xray."""


# ---------------------------------------------------------------- хендлеры


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = q1("SELECT * FROM users WHERE tg_id=?", (uid,))
    if not u and not is_admin(uid):
        context.user_data["await_code"] = True
        await screen(update, context, "Пришли промокод.")
        return
    await show_main(update, context)


async def show_main(update, context):
    uid = update.effective_user.id
    u = q1("SELECT * FROM users WHERE tg_id=?", (uid,))
    lines = [f"<b>{SERVICE_NAME}</b>"]
    if u:
        if u["plan"] == "lifetime":
            lines.append("Доступ: бессрочный")
        elif u["expires"]:
            left = (u["expires"] - now()) // 86400
            lines.append(f"Доступ до: {datetime.fromtimestamp(u['expires']).strftime('%d.%m.%Y')} ({left} дн.)")
        if not u["active"]:
            lines.append("⚠️ Профиль отключён")
    else:
        lines.append("Режим администратора")
    lines.append("\nВыбери протокол:")
    await screen(update, context, "\n".join(lines), main_kb(uid), ParseMode.HTML)


async def send_awg_conf(update, context, mode):
    uid = update.effective_user.id
    u = q1("SELECT * FROM users WHERE tg_id=?", (uid,))
    if not u:
        await screen(update, context, "Пришли промокод.")
        return
    if not u["active"]:
        await screen(update, context, "Профиль отключён. Обратись к тому, кто выдал доступ.")
        return

    qx("UPDATE users SET mode=? WHERE tg_id=?", (mode, uid))
    u = q1("SELECT * FROM users WHERE tg_id=?", (uid,))
    conf = build_client_conf(u, mode)
    fname = f"{SERVICE_NAME}-{'full' if mode == 'full' else 'rf'}.conf"

    caption = ("💼 Весь трафик через VPN" if mode == "full"
               else "📱 РФ напрямую, остальное через VPN")
    caption += ("\n\n1. Поставь AmneziaVPN (или AmneziaWG на iPhone)\n"
                "2. Импортируй этот файл\n3. Подключись")

    try:
        if update.message:
            await update.message.delete()
    except Exception:
        pass

    fd, tmp = tempfile.mkstemp(suffix=".conf")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(conf)
        with open(tmp, "rb") as f:
            await context.bot.send_document(
                chat_id=update.effective_chat.id,
                document=f,
                filename=fname,
                caption=caption,
                disable_content_type_detection=True,
            )
    finally:
        os.unlink(tmp)

    context.user_data.pop("screen_id", None)
    context.user_data.pop("screen_kb", None)
    await show_main(update, context)


async def send_xray(update, context):
    uid = update.effective_user.id
    u = q1("SELECT * FROM users WHERE tg_id=?", (uid,))
    if not u:
        await screen(update, context, "Пришли промокод.")
        return
    if not u["active"]:
        await screen(update, context, "Профиль отключён.")
        return
    if not u["xray_uuid"]:
        await screen(update, context, "Профиль Xray не заведён, сообщи администратору.")
        return

    link = xray_link(u["xray_uuid"], u["uname"] or str(uid))
    text = ("🚀 <b>Xray (VLESS Reality)</b>\n\n"
            "Скопируй ссылку и в приложении выбери «импорт из буфера»:\n\n"
            f"<code>{link}</code>\n\n"
            "iPhone: Streisand, Happ, V2Box\n"
            "Android: v2rayNG, NekoBox\nWindows: v2rayN")
    await screen(update, context, text, main_kb(uid), ParseMode.HTML)


async def show_traffic(update, context):
    uid = update.effective_user.id
    u = q1("SELECT * FROM users WHERE tg_id=?", (uid,))
    if not u:
        await screen(update, context, "Пришли промокод.")
        return
    t = q1("SELECT * FROM traffic_totals WHERE pub=?", (u["pub"],))
    dn = t["total_dn"] if t else 0
    up = t["total_up"] if t else 0
    text = (f"📊 <b>Трафик</b>\n\n"
            f"Скачано: {human_bytes(dn)}\nОтправлено: {human_bytes(up)}\n"
            f"Всего: {human_bytes(dn + up)}")
    await screen(update, context, text, main_kb(uid), ParseMode.HTML)


async def show_donate(update, context):
    text = "💜 <b>Поддержать</b>\n\nПроект живёт на энтузиазме и оплате сервера."
    if DONATE_INFO:
        text += f"\n\n{DONATE_INFO}"
    text += "\n\nМожно звёздами Telegram:"
    await screen(update, context, text, donate_kb(), ParseMode.HTML)


async def send_stars_invoice(update, context, amount):
    await context.bot.send_invoice(
        chat_id=update.effective_chat.id,
        title=f"Поддержка {SERVICE_NAME}",
        description=f"Спасибо! {amount} ⭐️ на поддержку сервиса",
        payload=f"donate_{amount}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{amount} ⭐️", amount=amount)],
    )


async def precheckout(update, context):
    await update.pre_checkout_query.answer(ok=True)


async def on_payment(update, context):
    sp = update.message.successful_payment
    stars = sp.total_amount
    qx("INSERT INTO donations (tg_id, stars, ts) VALUES (?,?,?)",
       (update.effective_user.id, stars, now()))
    await update.message.reply_text(f"Спасибо за поддержку! ⭐️ {stars}")


# ------------------------------------------------- админ


async def show_admin(update, context):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    users = visible_users(uid)
    active = sum(1 for u in users if u["active"])
    text = (f"⚙️ <b>Админ-панель</b>\n\n"
            f"Пользователей: {len(users)} (активных {active})")
    await screen(update, context, text, admin_kb(uid), ParseMode.HTML)


async def show_codes(update, context):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    if is_super(uid):
        rows = qall("SELECT * FROM codes ORDER BY created DESC LIMIT 30")
    else:
        rows = qall("SELECT * FROM codes WHERE owner=? ORDER BY created DESC LIMIT 30",
                    (uid,))
    if not rows:
        text = "📋 Кодов пока нет."
    else:
        lines = ["📋 <b>Коды</b>\n"]
        for r in rows:
            plan = "♾️" if r["plan"] == "lifetime" else f"⏳{r['days']}д"
            lines.append(f"<code>{r['code']}</code> {plan} осталось: {r['uses_left']}")
        text = "\n".join(lines)
    await screen(update, context, text, admin_kb(uid), ParseMode.HTML)


async def show_users(update, context):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    rows = visible_users(uid)
    if not rows:
        text = "👥 Пользователей пока нет."
    else:
        lines = ["👥 <b>Пользователи</b>\n"]
        for u in rows[:40]:
            mark = "✅" if u["active"] else "⛔"
            plan = "♾️" if u["plan"] == "lifetime" else (
                datetime.fromtimestamp(u["expires"]).strftime("%d.%m") if u["expires"] else "?"
            )
            uname = f"@{u['uname']}" if u["uname"] else (u["name"] or "—")
            lines.append(f"{mark} {uname} <code>{u['tg_id']}</code> {plan} {u['ip']}")
        text = "\n".join(lines)
    await screen(update, context, text, admin_kb(uid), ParseMode.HTML)


async def show_all_traffic(update, context):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    rows = visible_users(uid)
    lines = ["📈 <b>Трафик</b>\n"]
    total = 0
    for u in rows:
        t = q1("SELECT * FROM traffic_totals WHERE pub=?", (u["pub"],))
        s = (t["total_dn"] + t["total_up"]) if t else 0
        total += s
        uname = f"@{u['uname']}" if u["uname"] else (u["name"] or str(u["tg_id"]))
        lines.append(f"{uname}: {human_bytes(s)}")
    lines.append(f"\nВсего: {human_bytes(total)}")
    await screen(update, context, "\n".join(lines), admin_kb(uid), ParseMode.HTML)


async def show_subadmins(update, context):
    uid = update.effective_user.id
    if not is_super(uid):
        return
    rows = qall("SELECT * FROM admins")
    if not rows:
        text = ("👑 <b>Суб-админы</b>\n\nПока никого.\n\n"
                "Добавить: /addadmin &lt;tg_id&gt;\nУбрать: /deladmin &lt;tg_id&gt;")
    else:
        lines = ["👑 <b>Суб-админы</b>\n"]
        for r in rows:
            lines.append(f"<code>{r['tg_id']}</code> @{r['uname'] or '—'}")
        lines.append("\n/addadmin &lt;tg_id&gt; · /deladmin &lt;tg_id&gt;")
        text = "\n".join(lines)
    await screen(update, context, text, admin_kb(uid), ParseMode.HTML)


# ------------------------------------------------- команды админа


def parse_date_arg(arg, base_expires=None):
    """'14.12.2026' или '14.12' -> timestamp. Время суток берём от текущего срока,
    чтобы цепочка продлений не сползала по часам."""
    parts = arg.split(".")
    if len(parts) == 2:
        parts.append(str(datetime.now().year))
    if len(parts) != 3:
        raise ValueError(arg)
    d, m, y = (int(x) for x in parts)
    if y < 100:
        y += 2000
    src = datetime.fromtimestamp(base_expires) if base_expires else datetime.now()
    return int(datetime(y, m, d, src.hour, src.minute, src.second).timestamp())


async def cmd_grant(update, context):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    try:
        target = int(context.args[0])
        arg = context.args[1].lower()
    except Exception:
        await update.message.reply_text(
            "Формат: /grant <tg_id> <дней|ДД.ММ.ГГГГ|lifetime>")
        return
    if not can_see_user(uid, target):
        await update.message.reply_text("Пользователь не найден.")
        return

    if arg == "lifetime":
        qx("UPDATE users SET plan='lifetime', expires=NULL, notice_stage=0 WHERE tg_id=?",
           (target,))
        msg = "Доступ сделан бессрочным."
    elif "." in arg:
        cur = q1("SELECT expires FROM users WHERE tg_id=?", (target,))
        try:
            ts = parse_date_arg(arg, cur["expires"] if cur else None)
        except Exception:
            await update.message.reply_text("Дата не понята. Пример: /grant %d 14.12.2026" % target)
            return
        qx("UPDATE users SET plan='limited', expires=?, notice_stage=0 WHERE tg_id=?",
           (ts, target))
        msg = f"Доступ до {datetime.fromtimestamp(ts).strftime('%d.%m.%Y')}."
    else:
        try:
            days = int(arg)
        except ValueError:
            await update.message.reply_text(
                "Формат: /grant <tg_id> <дней|ДД.ММ.ГГГГ|lifetime>")
            return
        cur = q1("SELECT expires FROM users WHERE tg_id=?", (target,))
        base = max(cur["expires"] or now(), now()) if cur else now()
        qx("UPDATE users SET plan='limited', expires=?, notice_stage=0 WHERE tg_id=?",
           (base + days * 86400, target))
        msg = f"Продлено на {days} дн."

    enable_profile(target)
    await update.message.reply_text(msg)
    try:
        await context.bot.send_message(target, f"Твой доступ обновлён: {msg}")
    except Exception:
        pass


async def cmd_revoke(update, context):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    try:
        target = int(context.args[0])
    except Exception:
        await update.message.reply_text("Формат: /revoke <tg_id>")
        return
    if not can_see_user(uid, target):
        await update.message.reply_text("Пользователь не найден.")
        return
    disable_profile(target)
    await update.message.reply_text("Доступ отключён.")


async def cmd_addadmin(update, context):
    if not is_super(update.effective_user.id):
        return
    try:
        target = int(context.args[0])
    except Exception:
        await update.message.reply_text("Формат: /addadmin <tg_id>")
        return
    qx("INSERT OR REPLACE INTO admins (tg_id, uname, added_by, created) VALUES (?,?,?,?)",
       (target, None, update.effective_user.id, now()))
    await update.message.reply_text("Админ добавлен.")


async def cmd_deladmin(update, context):
    if not is_super(update.effective_user.id):
        return
    try:
        target = int(context.args[0])
    except Exception:
        await update.message.reply_text("Формат: /deladmin <tg_id>")
        return
    qx("DELETE FROM admins WHERE tg_id=?", (target,))
    await update.message.reply_text("Админ удалён.")


async def cmd_broadcast(update, context):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    text = " ".join(context.args).strip()
    if not text:
        await update.message.reply_text("Формат: /broadcast <текст>")
        return

    markup = None
    if "/config" in text:
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔄 Обновить мой конфиг", callback_data="refresh_conf")]]
        )

    targets = visible_users(uid)
    sent = 0
    for u in targets:
        try:
            await context.bot.send_message(u["tg_id"], text, reply_markup=markup)
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await update.message.reply_text(f"Отправлено: {sent} из {len(targets)}")


async def cb_refresh_conf(update, context):
    qry = update.callback_query
    await qry.answer()
    uid = qry.from_user.id
    u = q1("SELECT * FROM users WHERE tg_id=?", (uid,))
    if not u or not u["active"]:
        return
    conf = build_client_conf(u, u["mode"] or "full")
    fd, tmp = tempfile.mkstemp(suffix=".conf")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(conf)
        with open(tmp, "rb") as f:
            await context.bot.send_document(
                chat_id=uid, document=f,
                filename=f"{SERVICE_NAME}.conf",
                caption="Свежий конфиг — переимпортируй в приложении.",
                disable_content_type_detection=True,
            )
    finally:
        os.unlink(tmp)


# ------------------------------------------------- роутер текста


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    user = update.effective_user

    # --- ожидание ввода ---
    if context.user_data.pop("await_uses", None):
        await finish_code_creation(update, context, text)
        return

    # Пока профиля нет — любой текст проверяем как промокод.
    # Админ тоже заводит себе профиль кодом, поэтому роль здесь не смотрим.
    has_profile = q1("SELECT 1 FROM users WHERE tg_id=?", (uid,)) is not None
    if not has_profile:
        row = q1("SELECT * FROM codes WHERE code=? AND uses_left>0", (text,))
        if row:
            create_profile(uid, user.username, user.full_name,
                           row["plan"], row["days"], row["owner"])
            qx("UPDATE codes SET uses_left=uses_left-1 WHERE code=?", (text,))
            context.user_data.pop("await_code", None)
            await screen(update, context, "✅ Доступ открыт. Выбирай протокол.",
                         main_kb(uid))
            return
        # не админ и кода нет — дальше меню не пускаем
        if not is_admin(uid):
            await screen(update, context, "Пришли промокод.")
            return

    # --- навигация ---
    if text == B_AWG:
        await screen(update, context,
                     "🛡 <b>AmneziaWG</b>\n\nВыбери режим:", awg_kb(), ParseMode.HTML)
    elif text == B_FULL:
        await send_awg_conf(update, context, "full")
    elif text == B_SPLIT:
        await send_awg_conf(update, context, "allow")
    elif text == B_XRAY:
        await send_xray(update, context)
    elif text == B_HELP:
        await screen(update, context, HELP_TEXT, main_kb(uid), ParseMode.HTML)
    elif text == B_TRAFFIC:
        await show_traffic(update, context)
    elif text == B_DONATE:
        await show_donate(update, context)
    elif text in STARS:
        try:
            if update.message:
                await update.message.delete()
        except Exception:
            pass
        await send_stars_invoice(update, context, STARS[text])
    elif text == B_EXTEND:
        await screen(update, context,
                     "💎 Продление\n\nНапиши тому, кто выдал тебе доступ.",
                     main_kb(uid))
    elif text == B_ADMIN:
        await show_admin(update, context)
    elif text == B_NEWCODE and is_admin(uid):
        await screen(update, context, "Тип доступа:", plan_kb())
    elif text in (B_LIFETIME, B_LIMITED) and is_admin(uid):
        context.user_data["new_plan"] = ("lifetime" if text == B_LIFETIME else "limited")
        context.user_data["await_uses"] = True
        await screen(update, context, "Сколько активаций?", uses_kb())
    elif text == B_CODES and is_admin(uid):
        await show_codes(update, context)
    elif text == B_USERS and is_admin(uid):
        await show_users(update, context)
    elif text == B_ALLTRAF and is_admin(uid):
        await show_all_traffic(update, context)
    elif text == B_BROADCAST and is_admin(uid):
        await screen(update, context,
                     "📣 Рассылка\n\n/broadcast текст\n\n"
                     "Добавь в текст /config — придёт кнопка обновления конфига.",
                     admin_kb(uid))
    elif text == B_SUBADMINS and is_super(uid):
        await show_subadmins(update, context)
    elif text == B_BACK:
        await show_main(update, context)
    else:
        await show_main(update, context)


async def finish_code_creation(update, context, text):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    if text == B_BACK:
        await show_admin(update, context)
        return
    try:
        uses = int(text)
    except ValueError:
        context.user_data["await_uses"] = True
        await screen(update, context, "Нужно число. Сколько активаций?", uses_kb())
        return

    plan = context.user_data.pop("new_plan", "lifetime")
    code = secrets.token_hex(3)
    qx("""INSERT INTO codes (code, uses_left, label, created, plan, days, owner)
          VALUES (?,?,?,?,?,?,?)""",
       (code, uses, None, now(), plan,
        None if plan == "lifetime" else DEFAULT_DAYS, uid))
    plan_h = "бессрочный" if plan == "lifetime" else f"{DEFAULT_DAYS} дней"
    await screen(update, context,
                 f"✅ Код создан\n\n<code>{code}</code>\n\n"
                 f"Тип: {plan_h}\nАктиваций: {uses}",
                 admin_kb(uid), ParseMode.HTML)


# ---------------------------------------------------------------- срок действия


async def check_expiry(context: ContextTypes.DEFAULT_TYPE):
    """Раз в час: напоминания и отключение просроченных."""
    rows = qall("SELECT * FROM users WHERE plan='limited' AND expires IS NOT NULL")
    for u in rows:
        left = u["expires"] - now()
        stage = u["notice_stage"] or 0

        if left > WARN_DAYS * 86400:
            continue

        if 0 < left <= WARN_DAYS * 86400 and stage < 1:
            qx("UPDATE users SET notice_stage=1 WHERE tg_id=?", (u["tg_id"],))
            try:
                await context.bot.send_message(
                    u["tg_id"], f"⏳ Доступ заканчивается через {left // 86400 + 1} дн."
                )
            except Exception:
                pass

        elif GRACE_DAYS and -GRACE_DAYS * 86400 < left <= 0 and stage < 2:
            qx("UPDATE users SET notice_stage=2 WHERE tg_id=?", (u["tg_id"],))
            try:
                await context.bot.send_message(
                    u["tg_id"],
                    f"⚠️ Срок доступа истёк. Отключение через {GRACE_DAYS} дн.",
                )
            except Exception:
                pass

        elif left <= -GRACE_DAYS * 86400 and u["active"]:
            qx("UPDATE users SET notice_stage=2 WHERE tg_id=?", (u["tg_id"],))
            disable_profile(u["tg_id"])
            try:
                await context.bot.send_message(
                    u["tg_id"],
                    "⛔ Срок доступа истёк — VPN отключён.\n"
                    "Напиши админу, если нужно продлить.",
                )
            except Exception:
                pass


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Упавший хендлер не должен оставлять человека с пустым экраном."""
    log.error("сбой при обработке апдейта", exc_info=context.error)

    if not isinstance(update, Update) or not update.effective_chat:
        return

    try:
        await context.bot.send_message(
            update.effective_chat.id,
            "Связь с Telegram подвисла, действие не прошло. Нажми кнопку ещё раз.",
        )
        context.user_data.pop("screen_id", None)
        context.user_data.pop("screen_kb", None)
        await show_main(update, context)
    except Exception:
        pass


# ---------------------------------------------------------------- запуск


def main():
    init_db()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .read_timeout(20)
        .connect_timeout(10)
        .pool_timeout(5)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("grant", cmd_grant))
    app.add_handler(CommandHandler("revoke", cmd_revoke))
    app.add_handler(CommandHandler("addadmin", cmd_addadmin))
    app.add_handler(CommandHandler("deladmin", cmd_deladmin))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CallbackQueryHandler(cb_refresh_conf, pattern="^refresh_conf$"))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, on_payment))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    app.add_error_handler(on_error)

    app.job_queue.run_repeating(check_expiry, interval=CHECK_INTERVAL, first=60)

    log.info("бот %s запускается", SERVICE_NAME)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
