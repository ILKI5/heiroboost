import os
import hmac
import hashlib
import json
import logging
import asyncio
import time
import re
from pathlib import Path
from urllib.parse import parse_qsl
from html import escape
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, List

from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardMarkup, WebAppInfo, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("HEUPOboost")


def load_keys(path: str = "key.txt") -> None:
    key_path = Path(__file__).resolve().parent / path
    if not key_path.exists():
        log.warning("Файл %s не найден — используем только os.environ", key_path)
        return
    for raw_line in key_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_keys()


def _require(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Не задана переменная {name} (добавьте в key.txt или окружение)")
    return val


BOT_TOKEN = _require("BOT_TOKEN")
ADMIN_CHAT_ID = int(_require("ADMIN_CHAT_ID"))
WEBAPP_ORIGIN = _require("WEBAPP_ORIGIN").rstrip("/")
SHEETS_API_URL = _require("SHEETS_API_URL")
SHEETS_API_SECRET = _require("SHEETS_API_SECRET")
TWIBOOST_API_KEY = _require("TWIBOOST_API_KEY")
PORT = int(os.getenv("PORT", "8080"))
CATALOG_PATH = Path(__file__).resolve().parent / os.getenv("CATALOG_PATH", "services.json")
PAGE_SIZE = 12

BONUS_CHANNEL_ID = int(os.getenv("BONUS_CHANNEL_ID", "-1005772675986"))
BONUS_CHANNEL_URL = os.getenv("BONUS_CHANNEL_URL", "https://t.me/HEUPO_BOOST_CHANNEL")
BONUS_CHANNEL_USERNAME = os.getenv("BONUS_CHANNEL_USERNAME", "HEUPO_BOOST_CHANNEL")
REFERRAL_BONUS = float(os.getenv("REFERRAL_BONUS", "0.20"))
BOT_USERNAME = os.getenv("BOT_USERNAME", "HEUPO_BOOST_bot")

# Установка часового пояса для логов (Москва)
MSK = timezone(timedelta(hours=3))
def now_msk():
    return datetime.now(MSK).strftime("%d.%m.%Y %H:%M:%S")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
http: ClientSession | None = None

CATALOG_BY_ID: Dict[str, dict] = {}
NETWORKS_LIST: List[tuple[str, int]] = []
SERVICES_BY_NET_CAT: Dict[str, Dict[str, List[dict]]] = {}
CATEGORIES_BY_NET: Dict[str, List[tuple[str, int]]] = {}


def init_catalog_cache():
    global CATALOG_BY_ID, NETWORKS_LIST, SERVICES_BY_NET_CAT, CATEGORIES_BY_NET
    if not CATALOG_PATH.exists():
        log.warning("Файл каталога %s не найден!", CATALOG_PATH)
        return
    try:
        data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            log.error("services.json должен быть списком!")
            return
        cat_by_id: Dict[str, dict] = {}
        by_net_cat: Dict[str, Dict[str, List[dict]]] = {}
        for item in data:
            if not (isinstance(item, dict) and item.get("service") is not None):
                continue
            sid = str(item["service"])
            net = str(item.get("network") or "Прочее")
            cat = str(item.get("category") or "Без категории")
            cat_by_id[sid] = item
            by_net_cat.setdefault(net, {}).setdefault(cat, []).append(item)
        for net in by_net_cat:
            for cat in by_net_cat[net]:
                by_net_cat[net][cat].sort(key=lambda x: str(x.get("name", "")).casefold())
        net_list = sorted(
            [(net, sum(len(v) for v in cats.values())) for net, cats in by_net_cat.items()],
            key=lambda x: x[0].casefold(),
        )
        cats_by_net: Dict[str, List[tuple[str, int]]] = {}
        for net, cats in by_net_cat.items():
            cats_by_net[net] = sorted(
                [(cat, len(items)) for cat, items in cats.items()],
                key=lambda x: x[0].casefold(),
            )
        CATALOG_BY_ID = cat_by_id
        NETWORKS_LIST = net_list
        SERVICES_BY_NET_CAT = by_net_cat
        CATEGORIES_BY_NET = cats_by_net
        log.info("Каталог загружен: %d услуг, %d соцсетей.", len(cat_by_id), len(net_list))
    except Exception as exc:
        log.exception("Ошибка инициализации каталога: %s", exc)


init_catalog_cache()


def get_service(service_id: str) -> Optional[dict]:
    return CATALOG_BY_ID.get(str(service_id))


PREMIUM_EMOJI_IDS = {
    "Авито": "5206315603379373105", "Дзен": "5359312848247857963",
    "Одноклассники": "5359535718395812756", "Яндекс Маркет": "5206690180362158433",
    "Яндекс Музыка": "5359586068297425068", "CoinMarketCap": "5345803067272994307",
    "Facebook": "5355254460635428635", "Github": "5357135871059440242",
    "Instagram": "5355097780228470775", "Kick": "5289683581474464897",
    "Likee": "5352672553930342216", "Linkedin": "5357053089859772828",
    "MAX": "5458653586378469798", "Medium": "5456341901835772035",
    "Ozon": "5206507661431947835", "Pinterest": "5352595631066071365",
    "Rutube": "5375542803809979254", "RuTube": "5375542803809979254",
    "Spotify": "5206361550939506453", "Steam": "5206370578960760792",
    "Telegram": "5285350148451344065", "Tg Premium": "5789911984283586269",
    "Threads": "5273863760929372027", "TikTok": "5353034628263330616",
    "Twitch": "5352759664457038886", "Twitter": "5357203031463050136",
    "Twitter X": "5357203031463050136", "VC.ru": "5359557455225299074",
    "VK": "5359619818150436536", "ВКонтакте": "5359619818150436536",
    "Wibes": "5445058185230571497", "Wildberries": "5420219968451003929",
    "Yappy": "5068989216705217525", "YouTube": "5454010052421626926",
}

MENU_EMOJI_IDS = {
    "catalog": "5766994197705921104",
    "profile": "5879770735999717115",
    "topup": "5469840039154332182",
    "menu": "5850309953293653168",
    "support": "6030400221232501136",
    "bonus": "6032644646587338669",
    "check": "5870993495932029789",
}


def tg_icon(name: str) -> str:
    n = name.lower()
    if "telegram" in n: return "✈️"
    if "vk" in n or "вконтакте" in n: return "🟦"
    if "youtube" in n: return "▶️"
    if "instagram" in n: return "📸"
    if "tiktok" in n: return "🎵"
    if "twitter" in n: return "🐦"
    if "twitch" in n: return "🟣"
    return "🌐"


def premium_emoji_html(net: str) -> str:
    emoji_id = PREMIUM_EMOJI_IDS.get(net)
    fallback = tg_icon(net)
    if not emoji_id:
        return fallback
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


class BotOrder(StatesGroup):
    waiting_link = State()
    waiting_comments = State()
    waiting_poll_answer = State()
    waiting_quantity = State()
    confirming = State()


class BotTopup(StatesGroup):
    waiting_amount = State()


class BotSupport(StatesGroup):
    waiting_question = State()


def cors_headers():
    return {
        "Access-Control-Allow-Origin": WEBAPP_ORIGIN,
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "86400",
        "Vary": "Origin",
    }


def validate_init_data(raw: str) -> dict:
    if not raw:
        raise ValueError("Telegram initData отсутствует")
    pairs = dict(parse_qsl(raw, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise ValueError("В initData отсутствует hash")
    auth_date = int(pairs.get("auth_date", "0"))
    if not auth_date or time.time() - auth_date > 86400:
        raise ValueError("initData устарел")
    check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise ValueError("Неверная подпись initData")
    user = json.loads(pairs.get("user", "{}"))
    if not user.get("id"):
        raise ValueError("В initData нет пользователя")
    return user


def format_money(v):
    return f"{Decimal(str(v)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,}".replace(",", " ") + " ₽"


def format_unit_price(rate):
    u = Decimal(str(rate)) / Decimal(1000)
    if u >= 1:
        return f"{u.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)} ₽"
    return f"{u.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)} ₽"


def clean_service_name(item: dict) -> str:
    name = str(item.get("name") or "Услуга")
    net = str(item.get("network") or "").strip()
    if net:
        name = re.sub(re.escape(net), " ", name, flags=re.IGNORECASE)
    name = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+", " ", name)
    name = name.replace("\u00A0", " ").replace("\u200B", "").replace("\uFEFF", "")
    name = re.sub(r"[\(\)\[\]\{\}]", " ", name)
    name = re.sub(r"[\-—·|:,]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" -—·|:,")
    return name or str(item.get("name") or "Услуга")


def order_cost(rate, quantity):
    return float((Decimal(str(rate)) * Decimal(int(quantity)) / Decimal(1000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


async def sheets(action: str, **fields):
    if http is None:
        raise RuntimeError("HTTP session не запущена")
    body = {"secret": SHEETS_API_SECRET, "action": action, **fields}
    async with http.post(SHEETS_API_URL, json=body, allow_redirects=True) as resp:
        raw = await resp.text()
        try:
            result = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Sheets вернул не JSON ({resp.status})") from exc
        if resp.status >= 400 or not result.get("ok"):
            raise RuntimeError(str(result.get("error", f"Sheets error {resp.status}")))
        return result


async def execute_provider_order(user_id, item, link, quantity, comments=None, answer_number=None):
    service_id = str(item["service"])
    charge = order_cost(item["rate"], quantity)
    if charge <= 0:
        raise ValueError("Некорректная сумма")

    charged = await sheets("charge", user_id=user_id, amount=charge, comment=f"Заказ #{service_id}")
    if http is None:
        await sheets("refund", user_id=user_id, amount=charge, comment="Возврат")
        raise RuntimeError("API недоступен")

    params = {
        "action": "add", "service": service_id, "link": link,
        "quantity": str(quantity), "key": TWIBOOST_API_KEY,
    }
    if comments:
        params["comments"] = comments
    if answer_number:
        params["answer_number"] = str(answer_number)

    try:
        async with http.get("https://twiboost.com/api/v2", params=params, timeout=ClientTimeout(total=35)) as r:
            data = json.loads(await r.text())
    except Exception:
        log.exception("Twiboost error %s", user_id)
        raise RuntimeError("Статус заказа уточняется у поставщика.")

    pid = data.get("order")
    if pid is None:
        err = str(data.get("error", "Отказ"))
        await sheets("refund", user_id=user_id, amount=charge, comment=f"Возврат: {service_id}")
        raise RuntimeError(f"Поставщик отклонил: {err}")

    pid = str(pid)
    new_balance = float(charged.get("balance", 0))

    try:
        chat = await bot.get_chat(user_id)
        name = escape(chat.first_name or "Пользователь")
        uname = f"@{chat.username}" if chat.username else "не указан"
    except Exception:
        name, uname = "Пользователь", "не указан"

    net = str(item.get("network", "—"))
    icon = tg_icon(net)

    # --- Уведомление админу об УСПЕШНОМ заказе ---
    admin_text = (
        "🛒 <b>Новый заказ (Успешно)</b>\n"
        f"🕒 <i>{now_msk()}</i>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 {name} ({uname})\n🆔 <code>{user_id}</code>\n"
        f"{icon} {escape(net)}\n📁 {escape(str(item.get('category', '—')))}\n"
        f"⚙️ {escape(str(item.get('name')))} [#{service_id}]\n"
        f"🔗 <code>{escape(link)}</code>\n📊 <code>{quantity}</code>\n"
        f"💰 <code>{format_money(charge)}</code>\n🧾 <code>#{pid}</code>\n\n#id{user_id}"
    )
    try:
        await bot.send_message(ADMIN_CHAT_ID, admin_text, parse_mode="HTML")
    except Exception:
        pass

    receipt = (
        "💎 <b>Заказ оформлен!</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        f"{icon} {escape(net)}\n📁 {escape(str(item.get('category', '—')))}\n"
        f"⚙️ {escape(str(item.get('name')))}\n🔗 <code>{escape(link)}</code>\n"
        f"📊 <code>{quantity} шт.</code>\n━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <code>{format_money(charge)}</code>\n"
        f"💳 <b>{format_money(new_balance)}</b>\n🧾 <code>#{pid}</code>\n\n"
        "<i>Заказ запущен!</i>"
    )
    try:
        await bot.send_message(user_id, receipt, parse_mode="HTML")
    except Exception:
        pass

    return {"provider_id": pid, "new_balance": new_balance, "charge": charge}


async def check_channel_subscription(user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(BONUS_CHANNEL_ID, user_id)
        return member.status not in ("left", "kicked")
    except TelegramBadRequest as exc:
        log.warning("get_chat_member(%s, %s) fail: %s", BONUS_CHANNEL_ID, user_id, exc)
        return False
    except Exception as exc:
        log.exception("check_channel_subscription fail: %s", exc)
        return False


def _url_btn(text: str, url: str):
    return InlineKeyboardButton(text=text, url=url)


def subscribe_kb(is_subscribed: bool):
    rows = [[_url_btn("📢 Подписаться на канал", BONUS_CHANNEL_URL)]]
    if not is_subscribed:
        rows.append([make_btn("✅ Я подписался", "check:sub", MENU_EMOJI_IDS.get("check"))])
    else:
        rows.append([make_btn("🏠 В меню", "bot:menu", MENU_EMOJI_IDS.get("menu"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_subscribe_screen(target, edit: bool = False):
    if isinstance(target, types.CallbackQuery):
        user = target.from_user
        msg = target.message
        answer = target.answer
    else:
        user = target.from_user
        msg = target
        answer = None

    is_sub = await check_channel_subscription(user.id)
    text = (
        "🔒 <b>Доступ к боту — после подписки на канал</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Подпишитесь на <a href=\"{BONUS_CHANNEL_URL}\">@{BONUS_CHANNEL_USERNAME}</a>, "
        "затем нажмите «✅ Я подписался».\n\n"
        "<i>Это нужно, чтобы получать актуальные новости и бонусы.</i>"
    )
    kb = subscribe_kb(is_sub)
    if edit and isinstance(target, types.CallbackQuery):
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            await msg.answer(text, reply_markup=kb, parse_mode="HTML")
    else:
        await msg.answer(text, reply_markup=kb, parse_mode="HTML")
    if answer:
        await answer()


async def require_subscription(m: types.Message | types.CallbackQuery) -> bool:
    user = m.from_user
    if await check_channel_subscription(user.id):
        return True
    await send_subscribe_screen(m, edit=isinstance(m, types.CallbackQuery))
    return False


def make_btn(text, callback_data=None, emoji_id=None, web_app=None):
    kw = {"text": text}
    if callback_data is not None:
        kw["callback_data"] = callback_data
    if web_app is not None:
        kw["web_app"] = web_app
    if emoji_id:
        kw["icon_custom_emoji_id"] = str(emoji_id)
    return InlineKeyboardButton(**kw)


def main_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [make_btn("Каталог", "cat:home", MENU_EMOJI_IDS.get("catalog")),
         make_btn("Профиль", "bot:profile", MENU_EMOJI_IDS.get("profile"))],
        [make_btn("Пополнить баланс", "bot:topup", MENU_EMOJI_IDS.get("topup")),
         make_btn("Поддержка", "bot:support", MENU_EMOJI_IDS.get("support"))],
        [make_btn("Бонусная программа", "bot:bonus", MENU_EMOJI_IDS.get("bonus"))],
    ])


def networks_kb():
    buttons, row = [], []
    for i, (net, cnt) in enumerate(NETWORKS_LIST):
        row.append(make_btn(f"{net} · {cnt}", f"net:{i}", PREMIUM_EMOJI_IDS.get(net)))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([make_btn("Профиль", "bot:profile", MENU_EMOJI_IDS.get("profile")),
                    make_btn("Меню", "bot:menu", MENU_EMOJI_IDS.get("menu"))])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def categories_kb(net_idx: int):
    if not (0 <= net_idx < len(NETWORKS_LIST)):
        return None, []
    net, _ = NETWORKS_LIST[net_idx]
    cats = CATEGORIES_BY_NET.get(net, [])
    buttons = [[make_btn(f"{cat} · {cnt}", f"catlist:{net_idx}:{i}")]
               for i, (cat, cnt) in enumerate(cats)]
    buttons.append([make_btn("« К соцсетям", "cat:home"),
                    make_btn("Меню", "bot:menu", MENU_EMOJI_IDS.get("menu"))])
    return net, InlineKeyboardMarkup(inline_keyboard=buttons)


def services_kb(net_idx: int, cat_idx: int, page: int = 0):
    if not (0 <= net_idx < len(NETWORKS_LIST)):
        return None, [], 1, 0, InlineKeyboardMarkup(inline_keyboard=[])
    net, _ = NETWORKS_LIST[net_idx]
    cats = CATEGORIES_BY_NET.get(net, [])
    if not (0 <= cat_idx < len(cats)):
        cat_idx = 0
    cat = cats[cat_idx][0] if cats else ""
    items = SERVICES_BY_NET_CAT.get(net, {}).get(cat, [])
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))

    buttons = []
    for item in items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        name = str(item.get("name", "Услуга"))
        price = format_unit_price(item.get("rate", 0))
        buttons.append([make_btn(
            f"{name[:34]} · {price}/шт",
            f"srv:{item['service']}:{net_idx}:{cat_idx}:{page}",
        )])

    nav = []
    if page > 0:
        nav.append(make_btn("⬅️", f"srvpage:{net_idx}:{cat_idx}:{page-1}"))
    nav.append(make_btn(f"{page+1}/{pages}", "cat:noop"))
    if page + 1 < pages:
        nav.append(make_btn("➡️", f"srvpage:{net_idx}:{cat_idx}:{page+1}"))
    if nav:
        buttons.append(nav)

    single_cat = len(cats) == 1 and (not cat or str(cat).casefold() == net.casefold())
    back_btn = (make_btn("« К соцсетям", "cat:home") if single_cat
                else make_btn("« К категориям", f"net:{net_idx}"))
    buttons.append([back_btn, make_btn("Меню", "bot:menu", MENU_EMOJI_IDS.get("menu"))])
    return net, items, pages, page, InlineKeyboardMarkup(inline_keyboard=buttons)


# ==========================================
# СТАРТ
# ==========================================

@dp.message(Command("start"))
async def cmd_start(m: types.Message, state: FSMContext):
    await state.clear()
    u = m.from_user
    log.info("/start %s", u.id)

    ref_id = None
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            ref_id = int(parts[1].replace("ref_", ""))
        except ValueError:
            ref_id = None

    prof = {}
    try:
        prof = await sheets(
            "get_user",
            user_id=u.id,
            username=u.username or "",
            full_name=u.full_name or "",
            referrer_id=ref_id or "",
        )
        log.info("get_user(%s) -> created=%s, referrer_id=%s",
                 u.id, prof.get("created"), prof.get("referrer_id"))
    except Exception as exc:
        log.exception("get_user fail: %s", exc)

    if prof.get("created"):
        try:
            await bot.send_message(
                ADMIN_CHAT_ID,
                f"🆕 <b>Новый пользователь</b>\n"
                f"👋 {escape(u.full_name)}\n"
                f"🔗 @{escape(u.username or '—')}\n"
                f"🆔 <code>{u.id}</code>\n"
                f"👥 Реферер: <code>{ref_id or '—'}</code>\n\n"
                f"<code>/send {u.id} </code> | <code>/addbalance {u.id} </code>\n#id{u.id}",
                parse_mode="HTML",
            )
        except Exception as exc:
            log.exception("admin notify fail: %s", exc)

    if not await check_channel_subscription(u.id):
        await send_subscribe_screen(m)
        return

    name = escape(u.first_name or "друг")
    text = (
        f'<tg-emoji emoji-id="5985478698722136468">👋</tg-emoji> '
        f'<b>Добро пожаловать, {name}!</b>\n'
        "━━━━━━━━━━━━━━━━━━━━\n"
        f'<tg-emoji emoji-id="5469834657560306406">🚀</tg-emoji> '
        '<b>HEUPOBoost</b> — быстрый старт в топе.\n\n'
        f'<tg-emoji emoji-id="5470136202919192154">🛒</tg-emoji> '
        '<b>Каталог</b> — 30+ площадок и 1900+ услуг\n'
        f'<tg-emoji emoji-id="5469840039154332182">💳</tg-emoji> '
        '<b>Баланс</b> — пополнение в пару кликов\n'
        f'<tg-emoji emoji-id="5471931967400356168">💬</tg-emoji> '
        '<b>Поддержка</b> — ответим в этом чате\n\n'
        f'<tg-emoji emoji-id="6032644646587338669">💬</tg-emoji> '
        '<b>Бонусная программа</b> — зарабатывай баланс за приглашение людей и получай бонус за их вход и каждое пополнение\n\n'
        f'<tg-emoji emoji-id="6030848053177486888">👇</tg-emoji> '
        'Что будем делать?'
    )
    await m.answer(text, reply_markup=main_menu_kb(), parse_mode="HTML")


@dp.callback_query(F.data == "check:sub")
async def cb_check_sub(c: types.CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    log.info("check:sub from %s", uid)

    ok = await check_channel_subscription(uid)
    log.info("check:sub(%s) -> subscribed=%s", uid, ok)
    if not ok:
        await c.answer("❌ Вы ещё не подписаны на канал", show_alert=True)
        return

    await c.answer("✅ Подписка подтверждена!")

    try:
        res = await sheets("referral_reward", referral_id=uid, amount=REFERRAL_BONUS)
        log.info("referral_reward(%s) -> %s", uid, res)
        if res.get("ok"):
            referrer_id = int(res["referrer_id"])
            bonus = float(res.get("bonus", REFERRAL_BONUS))
            new_balance = float(res.get("balance", 0))
            try:
                await bot.send_message(
                    referrer_id,
                    f"🎁 <b>Вам начислен бонус!</b>\n"
                    f"👥 Новый реферал подписался на канал.\n"
                    f"💰 <b>+{format_money(bonus)}</b>\n"
                    f"💳 <b>Баланс:</b> {format_money(new_balance)}",
                    parse_mode="HTML",
                )
            except Exception as exc:
                log.exception("notify referrer %s fail: %s", referrer_id, exc)
            try:
                await bot.send_message(
                    ADMIN_CHAT_ID,
                    f"🎁 <b>Реферальный бонус</b>\n"
                    f"👤 Пригласил: <code>{referrer_id}</code>\n"
                    f"👥 Реферал: <code>{uid}</code>\n"
                    f"💰 <b>{format_money(bonus)}</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
    except Exception as exc:
        log.warning("referral_reward skip for %s: %s", uid, exc)

    name = escape(c.from_user.first_name or "друг")
    text = (
        f'<tg-emoji emoji-id="5985478698722136468">👋</tg-emoji> '
        f'<b>Добро пожаловать, {name}!</b>\n'
        "━━━━━━━━━━━━━━━━━━━━\n"
        f'<tg-emoji emoji-id="5469834657560306406">🚀</tg-emoji> '
        '<b>HEUPOBoost</b> — быстрый старт в топе.\n\n'
        f'<tg-emoji emoji-id="5470136202919192154">🛒</tg-emoji> '
        '<b>Каталог</b> — 30+ площадок и 1900+ услуг\n'
        f'<tg-emoji emoji-id="5469840039154332182">💳</tg-emoji> '
        '<b>Баланс</b> — пополнение в пару кликов\n'
        f'<tg-emoji emoji-id="5471931967400356168">💬</tg-emoji> '
        '<b>Поддержка</b> — ответим в этом чате\n\n'
        f'<tg-emoji emoji-id="6030848053177486888">👇</tg-emoji> '
        'Что будем делать?'
    )
    try:
        await c.message.edit_text(text, reply_markup=main_menu_kb(), parse_mode="HTML")
    except Exception:
        await c.message.answer(text, reply_markup=main_menu_kb(), parse_mode="HTML")


# ==========================================
# ГЛАВНОЕ МЕНЮ
# ==========================================

@dp.callback_query(F.data == "bot:menu")
async def cb_main_menu(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not await require_subscription(c):
        return
    text = (
        "👋 <b>Главное меню</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        "Автопродвижение и накрутка в топ.\n\nВыберите действие:"
    )
    try:
        await c.message.edit_text(text, reply_markup=main_menu_kb(), parse_mode="HTML")
    except Exception:
        await c.message.answer(text, reply_markup=main_menu_kb(), parse_mode="HTML")
    await c.answer()


@dp.message(Command("profile", "профиль", "баланс"))
async def cmd_profile(m: types.Message, state: FSMContext):
    await state.clear()
    if not await require_subscription(m):
        return
    await show_profile(m.chat.id, m.from_user)


@dp.callback_query(F.data == "bot:profile")
async def cb_profile(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not await require_subscription(c):
        return
    await show_profile(c.message.chat.id, c.from_user, c.message)
    await c.answer()


async def show_profile(chat_id, user, edit_msg=None):
    try:
        prof = await sheets("get_user", user_id=user.id, username=user.username or "", full_name=user.full_name or "")
        balance = float(prof.get("balance", 0))
    except Exception:
        balance = 0.0
    uname = f"@{user.username}" if user.username else "не указан"
    text = (
        f'<tg-emoji emoji-id="5190564364872101511">👤</tg-emoji> <b>Профиль</b>\n'
        "━━━━━━━━━━━━━━━━━━━━\n"
        f'<tg-emoji emoji-id="5469972306967175997">🔹</tg-emoji> <b>Имя:</b> {escape(user.full_name)}\n'
        f'<tg-emoji emoji-id="5469739257746728707">🔹</tg-emoji> <b>Username:</b> {escape(uname)}\n'
        f'<tg-emoji emoji-id="5875335525136602241">🆔</tg-emoji> <code>{user.id}</code>\n\n'
        f'<tg-emoji emoji-id="5769126056262898415">💳</tg-emoji> <b>Баланс:</b> <b>{format_money(balance)}</b>\n'
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<i>Пополняйте и заказывайте в 1 клик!</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [make_btn("Пополнить", "bot:topup", MENU_EMOJI_IDS.get("topup")),
         make_btn("Каталог", "cat:home", MENU_EMOJI_IDS.get("catalog"))],
        [make_btn("Бонусная программа", "bot:bonus", MENU_EMOJI_IDS.get("bonus"))],
        [make_btn("Поддержка", "bot:support", MENU_EMOJI_IDS.get("support")),
         make_btn("Обновить", "bot:profile")],
        [make_btn("Меню", "bot:menu", MENU_EMOJI_IDS.get("menu"))],
    ])
    if edit_msg:
        try:
            await edit_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
            return
        except Exception:
            pass
    await bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")


# ==========================================
# КАТАЛОГ
# ==========================================

@dp.message(Command("catalog", "каталог", "услуги"))
async def cmd_catalog(m: types.Message, state: FSMContext):
    await state.clear()
    if not await require_subscription(m):
        return
    await m.answer("🌐 <b>Выберите соцсеть:</b>", reply_markup=networks_kb(), parse_mode="HTML")


@dp.callback_query(F.data == "cat:home")
async def cb_cat_home(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not await require_subscription(c):
        return
    await c.message.edit_text("🌐 <b>Выберите соцсеть:</b>", reply_markup=networks_kb(), parse_mode="HTML")
    await c.answer()


@dp.callback_query(F.data.startswith("net:"))
async def cb_choose_network(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not await require_subscription(c):
        return
    idx = int(c.data.split(":")[1])
    net, _ = NETWORKS_LIST[idx]
    cats = CATEGORIES_BY_NET.get(net, [])
    if len(cats) == 1:
        cat_name = cats[0][0].strip()
        if cat_name.casefold() == net.casefold() or not cat_name:
            net, items, pages, page, kb = services_kb(idx, 0, 0)
            text = (
                f"{premium_emoji_html(net)} <b>{escape(net)}</b> · Услуги\n"
                f"Услуг: <b>{len(items)}</b> (стр. {page+1}/{pages})\n"
                "━━━━━━━━━━━━━━━━━━━━\nВыберите услугу:"
            )
            await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            await c.answer()
            return
    net, kb = categories_kb(idx)
    if not kb:
        await c.answer("Нет данных", show_alert=True)
        return
    total = sum(cnt for _, cnt in CATEGORIES_BY_NET.get(net, []))
    text = (
        f"{premium_emoji_html(net)} <b>{escape(net)}</b> · Категории\n"
        f"Всего услуг: <b>{total}</b>\n━━━━━━━━━━━━━━━━━━━━\nВыберите категорию:"
    )
    await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await c.answer()


@dp.callback_query(F.data.startswith("catlist:"))
async def cb_choose_category(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not await require_subscription(c):
        return
    parts = c.data.split(":")
    net_idx, cat_idx = int(parts[1]), int(parts[2])
    net, items, pages, page, kb = services_kb(net_idx, cat_idx, 0)
    cats = CATEGORIES_BY_NET.get(net, [])
    cat_name = cats[cat_idx][0] if cats else ""
    title = (f"{premium_emoji_html(net)} <b>{escape(net)}</b> · Услуги"
             if not cat_name or cat_name.casefold() == net.casefold()
             else f"{premium_emoji_html(net)} <b>{escape(net)}</b> · {escape(cat_name)}")
    text = (
        f"{title}\nУслуг: <b>{len(items)}</b> (стр. {page+1}/{pages})\n"
        "━━━━━━━━━━━━━━━━━━━━\nВыберите услугу:"
    )
    await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await c.answer()


@dp.callback_query(F.data.startswith("srvpage:"))
async def cb_srv_page(c: types.CallbackQuery):
    parts = c.data.split(":")
    net_idx, cat_idx, page = int(parts[1]), int(parts[2]), int(parts[3])
    net, items, pages, page, kb = services_kb(net_idx, cat_idx, page)
    cats = CATEGORIES_BY_NET.get(net, [])
    cat_name = cats[cat_idx][0] if cats else ""
    title = (f"{premium_emoji_html(net)} <b>{escape(net)}</b> · Услуги"
             if not cat_name or cat_name.casefold() == net.casefold()
             else f"{premium_emoji_html(net)} <b>{escape(net)}</b> · {escape(cat_name)}")
    text = (
        f"{title}\nУслуг: <b>{len(items)}</b> (стр. {page+1}/{pages})\n"
        "━━━━━━━━━━━━━━━━━━━━\nВыберите услугу:"
    )
    await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await c.answer()


@dp.callback_query(F.data == "cat:noop")
async def cb_noop(c: types.CallbackQuery):
    await c.answer()


@dp.callback_query(F.data.startswith("srv:"))
async def cb_service_card(c: types.CallbackQuery, state: FSMContext):
    if not await require_subscription(c):
        return
    parts = c.data.split(":")
    srv_id = parts[1]
    net_idx = int(parts[2]) if len(parts) > 2 else 0
    cat_idx = int(parts[3]) if len(parts) > 3 else 0
    page = int(parts[4]) if len(parts) > 4 else 0
    item = get_service(srv_id)
    if not item:
        await c.answer("Услуга не найдена", show_alert=True)
        return
    net = str(item.get("network"))
    price = format_unit_price(item.get("rate", 0))
    desc = str(item.get("description") or "Быстро и качественно.")
    if len(desc) > 800:
        desc = desc[:800] + "…"
    text = (
        f"{premium_emoji_html(net)} <b>{escape(str(item.get('name')))}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🌐 <b>Площадка:</b> {escape(net)}\n"
        f"📁 <b>Категория:</b> {escape(str(item.get('category', '—')))}\n"
        f"🔢 <b>ID:</b> <code>{escape(srv_id)}</code>\n"
        f"💎 <b>Цена/шт:</b> <code>{price}</code>\n"
        f"📊 <b>Лимиты:</b> <code>{item.get('min')}</code>–<code>{item.get('max')}</code>\n\n"
        f"<b>Описание:</b>\n{escape(desc)}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [make_btn("🚀 Заказать", f"order:{srv_id}")],
        [make_btn("« К списку", f"srvpage:{net_idx}:{cat_idx}:{page}"),
         make_btn("Меню", "bot:menu", MENU_EMOJI_IDS.get("menu"))],
    ])
    await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await c.answer()


# ==========================================
# МАСТЕР ЗАКАЗА
# ==========================================

@dp.callback_query(F.data.startswith("order:"))
async def cb_start_order(c: types.CallbackQuery, state: FSMContext):
    if not await require_subscription(c):
        return
    srv_id = c.data.split(":")[1]
    item = get_service(srv_id)
    if not item:
        await c.answer("Недоступна", show_alert=True)
        return
    await state.set_state(BotOrder.waiting_link)
    await state.update_data(order_service_id=srv_id)
    net = str(item.get("network"))
    price = format_unit_price(item.get("rate", 0))
    await c.message.answer(
        f"{tg_icon(net)} <b>Заказ:</b> «{escape(str(item.get('name')))}»\n"
        f"Цена/шт: <code>{price}</code> | Лимиты: <code>{item['min']}</code>–<code>{item['max']}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🔗 <b>Шаг 1:</b> Отправьте ссылку:\n\n<i>/cancel — отмена</i>",
        parse_mode="HTML",
    )
    await c.answer()


@dp.message(Command("cancel"), StateFilter(BotOrder, BotTopup, BotSupport))
async def cmd_cancel(m: types.Message, state: FSMContext):
    await state.clear()
    await m.answer("❌ Отменено.", reply_markup=main_menu_kb())


@dp.message(BotOrder.waiting_link)
async def process_link(m: types.Message, state: FSMContext):
    link = (m.text or "").strip()
    if not link or len(link) > 700:
        await m.answer("⚠️ Некорректная ссылка:")
        return
    data = await state.get_data()
    item = get_service(str(data.get("order_service_id")))
    if not item:
        await state.clear()
        await m.answer("Услуга устарела. /catalog")
        return
    await state.update_data(order_link=link)
    t = item.get("type", "Default")
    if t in ("Custom Comments", "Mentions"):
        await state.set_state(BotOrder.waiting_comments)
        await m.answer(
            "💬 <b>Шаг 2:</b> Пришлите комментарии, каждый с новой строки.\n"
            f"От <code>{item['min']}</code> до <code>{item['max']}</code> шт.",
            parse_mode="HTML",
        )
        return
    if t == "Poll":
        await state.set_state(BotOrder.waiting_poll_answer)
        await m.answer("🎯 <b>Шаг 2:</b> Номер ответа в опросе:", parse_mode="HTML")
        return
    await state.set_state(BotOrder.waiting_quantity)
    await m.answer(
        f"📊 <b>Шаг 2:</b> Количество (от <code>{item['min']}</code> до <code>{item['max']}</code>):",
        parse_mode="HTML",
    )


@dp.message(BotOrder.waiting_comments)
async def process_comments(m: types.Message, state: FSMContext):
    lines = [x.strip() for x in (m.text or "").splitlines() if x.strip()]
    data = await state.get_data()
    item = get_service(str(data.get("order_service_id")))
    if not item:
        await state.clear()
        await m.answer("Услуга недоступна.")
        return
    mn, mx = int(item["min"]), int(item["max"])
    if not mn <= len(lines) <= mx:
        await m.answer(
            f"⚠️ Прислано <code>{len(lines)}</code> строк. Нужно от <code>{mn}</code> до <code>{mx}</code>.",
            parse_mode="HTML",
        )
        return
    await state.update_data(order_comments="\n".join(lines), order_quantity=len(lines))
    await show_order_confirm(m, state, item, len(lines))


@dp.message(BotOrder.waiting_poll_answer)
async def process_poll_answer(m: types.Message, state: FSMContext):
    ans = (m.text or "").strip()
    data = await state.get_data()
    item = get_service(str(data.get("order_service_id")))
    if not item:
        await state.clear()
        await m.answer("Услуга недоступна.")
        return
    await state.update_data(order_answer_number=ans)
    await state.set_state(BotOrder.waiting_quantity)
    await m.answer(
        f"📊 <b>Шаг 3:</b> Количество (от <code>{item['min']}</code> до <code>{item['max']}</code>):",
        parse_mode="HTML",
    )


@dp.message(BotOrder.waiting_quantity)
async def process_qty(m: types.Message, state: FSMContext):
    try:
        qty = int((m.text or "").strip())
    except ValueError:
        await m.answer("⚠️ Введите число:")
        return
    data = await state.get_data()
    item = get_service(str(data.get("order_service_id")))
    if not item:
        await state.clear()
        await m.answer("Услуга недоступна.")
        return
    mn, mx = int(item["min"]), int(item["max"])
    if not mn <= qty <= mx:
        await m.answer(f"⚠️ От <code>{mn}</code> до <code>{mx}</code>:", parse_mode="HTML")
        return
    await state.update_data(order_quantity=qty)
    await show_order_confirm(m, state, item, qty)


async def show_order_confirm(m: types.Message, state: FSMContext, item: dict, qty: int):
    data = await state.get_data()
    cost = order_cost(item["rate"], qty)
    await state.update_data(order_cost=cost)
    try:
        prof = await sheets("get_user", user_id=m.from_user.id)
        bal = float(prof.get("balance", 0))
    except Exception:
        bal = 0.0
    net = str(item.get("network"))
    text = (
        "📋 <b>Проверьте заказ:</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        f"{premium_emoji_html(net)} <b>[{escape(net)}] {escape(str(item.get('name')))}</b>\n"
        f"🔗 <code>{escape(data.get('order_link', '—'))}</code>\n"
        f"📊 <code>{qty} шт.</code>\n"
    )
    if data.get("order_comments"):
        text += f"💬 Комментариев: <code>{len(str(data['order_comments']).splitlines())}</code>\n"
    if data.get("order_answer_number"):
        text += f"🎯 Ответ: <code>{escape(str(data['order_answer_number']))}</code>\n"
    text += (
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>К списанию:</b> <b>{format_money(cost)}</b>\n"
        f"💳 <b>Баланс:</b> {format_money(bal)}\n"
    )
    if bal < cost:
        text += f"\n⚠️ Не хватает <b>{format_money(cost - bal)}</b>."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [make_btn("Пополнить", "bot:topup", MENU_EMOJI_IDS.get("topup"))],
            [make_btn("Отменить", "botorder:cancel")],
        ])
    else:
        text += "\nПодтвердить?"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [make_btn("✅ Подтвердить", "botorder:confirm")],
            [make_btn("Отменить", "botorder:cancel")],
        ])
    await state.set_state(BotOrder.confirming)
    await m.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data == "botorder:cancel", StateFilter(BotOrder.confirming))
async def cb_order_cancel(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("❌ Заказ отменён.", reply_markup=main_menu_kb())
    await c.answer()


@dp.callback_query(F.data == "botorder:confirm", StateFilter(BotOrder.confirming))
async def cb_order_confirm(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    item = get_service(str(data.get("order_service_id")))
    if not item:
        await state.clear()
        await c.message.edit_text("⚠️ Услуга недоступна.")
        await c.answer()
        return
    uid = c.from_user.id
    link = str(data.get("order_link"))
    qty = int(data.get("order_quantity", 0))
    comments = data.get("order_comments")
    ans = data.get("order_answer_number")
    await c.message.edit_text("⏳ <b>Создаём заказ…</b>", parse_mode="HTML")
    await state.clear()
    try:
        res = await execute_provider_order(uid, item, link, qty, comments, ans)
        net = str(item.get("network"))
        await c.message.edit_text(
            f"🎉 <b>Заказ #{escape(res['provider_id'])} запущен!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"{tg_icon(net)} {escape(str(item.get('name')))}\n"
            f"📊 <code>{qty} шт.</code>\n"
            f"💰 <code>{format_money(res['charge'])}</code>\n"
            f"💳 <b>{format_money(res['new_balance'])}</b>",
            reply_markup=main_menu_kb(),
            parse_mode="HTML",
        )
    except Exception as exc:
        error_msg = str(exc)
        
        # --- Уведомление админу об ОШИБКЕ ---
        try:
            admin_err_text = (
                "⚠️ <b>Ошибка при заказе!</b>\n"
                f"🕒 <i>{now_msk()}</i>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 {escape(c.from_user.full_name)} (@{escape(c.from_user.username or '—')})\n"
                f"🆔 <code>{uid}</code>\n"
                f"⚙️ Услуга: <b>{escape(str(item.get('name')))}</b> [#{item['service']}]\n"
                f"🔗 Ссылка: <code>{escape(link)}</code>\n"
                f"📊 Количество: <code>{qty}</code>\n"
                f"💰 Сумма: <b>{format_money(order_cost(item['rate'], qty))}</b>\n"
                f"❌ Ошибка: <code>{escape(error_msg)}</code>\n\n"
                f"#id{uid} #error"
            )
            await bot.send_message(ADMIN_CHAT_ID, admin_err_text, parse_mode="HTML")
        except Exception as e:
            log.error(f"Не удалось отправить уведомление об ошибке админу, свяжитесь с ним и передайте: {e}")

        await c.message.edit_text(
            "❌ <b>Не удалось создать заказ.</b>\n\nАдминистратор получил ошибку\nСредства возвращены на ваш баланс.",
            reply_markup=main_menu_kb(),
            parse_mode="HTML",
        )
    finally:
        await c.answer()


# ==========================================
# БОНУСНАЯ ПРОГРАММА
# ==========================================

async def show_bonus_screen(target, edit: bool = False):
    if isinstance(target, types.CallbackQuery):
        user = target.from_user
        msg = target.message
        answer = target.answer
    else:
        user = target.from_user
        msg = target
        answer = None

    is_sub = await check_channel_subscription(user.id)
    count = 0
    try:
        res = await sheets("ref_count", user_id=user.id)
        count = int(res.get("count", 0))
    except Exception as exc:
        log.exception("ref_count fail: %s", exc)

    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{user.id}"
    text = (
        f'<tg-emoji emoji-id="6032644646587338669">🎁</tg-emoji> <b>Бонусная программа</b>\n'
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Зарабатывайте <b>{format_money(REFERRAL_BONUS)}</b> за каждого реферала, "
        "который зайдёт в бота и подпишется на наш канал.\n"
        "ПОЛУЧАЙТЕ 10% ОТ ИХ ПОПОЛНЕНИЙ К СЕБЕ НА БАЛАНС!\n\n"
        f"📢 Канал: <a href=\"{BONUS_CHANNEL_URL}\">@{BONUS_CHANNEL_USERNAME}</a>\n\n"
        f"👥 <b>Вы пригласили:</b> <b>{count}</b> чел.\n"
        f"🔗 <b>Ваша ссылка:</b>\n<code>{ref_link}</code>\n\n"
        "<i>Бонус начисляется после подтверждения подписки реферала на канал.</i>"
    )

    rows = [
        [_url_btn("📢 Наш канал", BONUS_CHANNEL_URL)],
        [_url_btn("🔗 Поделиться ссылкой",
                  f"https://t.me/share/url?url={ref_link}&text=Зарабатывай+с+HEUPOBoost")],
    ]
    if not is_sub:
        rows.append([make_btn("✅ Я подписался", "check:sub", MENU_EMOJI_IDS.get("check"))])
    rows.append([make_btn("Меню", "bot:menu", MENU_EMOJI_IDS.get("menu"))])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    if edit and isinstance(target, types.CallbackQuery):
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            await msg.answer(text, reply_markup=kb, parse_mode="HTML")
    else:
        await msg.answer(text, reply_markup=kb, parse_mode="HTML")
    if answer:
        await answer()


@dp.callback_query(F.data == "bot:bonus")
async def cb_bonus(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not await check_channel_subscription(c.from_user.id):
        await send_subscribe_screen(c, edit=True)
        return
    await show_bonus_screen(c, edit=True)


@dp.message(Command("bonus", "бонус", "реферал"))
async def cmd_bonus(m: types.Message, state: FSMContext):
    await state.clear()
    if not await check_channel_subscription(m.from_user.id):
        await send_subscribe_screen(m)
        return
    await show_bonus_screen(m)


# ==========================================
# ПОПОЛНЕНИЕ
# ==========================================

@dp.callback_query(F.data == "bot:topup")
async def cb_topup_start(c: types.CallbackQuery, state: FSMContext):
    if not await require_subscription(c):
        return
    await state.set_state(BotTopup.waiting_amount)
    text = (
        f'<tg-emoji emoji-id="5469840039154332182">💳</tg-emoji> <b>Пополнение баланса</b>\n'
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введите сумму пополнения в рублях (от 10 до 100 000 ₽).\n\n"
        f'<tg-emoji emoji-id="5469968265402952575">💱</tg-emoji> '
        "<b>Принимаем любые валюты</b> — конвертация по курсу на момент зачисления.\n"
        f'<tg-emoji emoji-id="5470157458712340754">🕓</tg-emoji> '
        "<b>Пополнение ручное:</b> после заявки администратор проверит платёж и зачислит средства. "
        "Обычно это занимает от 5 до 30 минут.\n\n"
        "<i>Для отмены напишите /cancel</i>"
    )
    await c.message.edit_text(text, parse_mode="HTML")
    await c.answer()


@dp.message(BotTopup.waiting_amount)
async def process_topup_amount(m: types.Message, state: FSMContext):
    try:
        amt = round(float((m.text or "").strip().replace(",", ".")), 2)
        if not 10 <= amt <= 100000:
            raise ValueError
    except ValueError:
        await m.answer("⚠️ Введите число 10–100 000 ₽:")
        return
    await state.clear()
    u = m.from_user
    try:
        await bot.send_message(
            ADMIN_CHAT_ID,
            f"💳 <b>Запрос пополнения</b>\n"
            f"👤 {escape(u.full_name)} (@{escape(u.username or '—')})\n"
            f"🆔 <code>{u.id}</code>\n💰 <b>{format_money(amt)}</b>\n\n"
            f"<code>/addbalance {u.id} {amt}</code>\n#id{u.id}",
            parse_mode="HTML",
        )
    except Exception:
        pass
    await m.answer(
        f"✅ <b>Запрос отправлен!</b>\nСумма: <b>{format_money(amt)}</b>\n"
        "Баланс пополнится после подтверждения.",
        reply_markup=main_menu_kb(),
        parse_mode="HTML",
    )


# ==========================================
# ПОДДЕРЖКА
# ==========================================

@dp.callback_query(F.data == "bot:support")
async def cb_support_start(c: types.CallbackQuery, state: FSMContext):
    if not await require_subscription(c):
        return
    await state.set_state(BotSupport.waiting_question)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [make_btn("Отмена", "bot:menu", MENU_EMOJI_IDS.get("menu"))]
    ])
    await c.message.edit_text(
        "💬 <b>Поддержка</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        "Опишите вопрос одним сообщением.\n\n<i>/cancel — отмена</i>",
        reply_markup=kb, parse_mode="HTML",
    )
    await c.answer()


@dp.message(Command("support", "поддержка", "help"))
async def cmd_support(m: types.Message, state: FSMContext):
    if not await require_subscription(m):
        return
    await state.set_state(BotSupport.waiting_question)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [make_btn("Отмена", "bot:menu", MENU_EMOJI_IDS.get("menu"))]
    ])
    await m.answer(
        "💬 <b>Поддержка</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        "Опишите вопрос одним сообщением.\n\n<i>/cancel — отмена</i>",
        reply_markup=kb, parse_mode="HTML",
    )


@dp.message(BotSupport.waiting_question)
async def process_support_question(m: types.Message, state: FSMContext):
    text = (m.text or m.caption or "").strip()
    if not text:
        await m.answer("⚠️ Напишите вопрос текстом:")
        return
    await state.clear()
    u = m.from_user
    admin_msg = (
        "🆘 <b>Обращение</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 {escape(u.full_name)} (@{escape(u.username or '—')})\n"
        f"🆔 <code>{u.id}</code>\n\n<b>Вопрос:</b>\n{escape(text)}\n\n"
        f"<code>/send {u.id} </code>\n#id{u.id}"
    )
    try:
        await bot.send_message(ADMIN_CHAT_ID, admin_msg, parse_mode="HTML")
        if m.content_type != types.ContentType.TEXT:
            await bot.copy_message(ADMIN_CHAT_ID, m.chat.id, m.message_id)
    except Exception as exc:
        log.exception("support fail: %s", exc)
    await m.answer(
        "✅ <b>Вопрос передан!</b>\nАдминистратор ответит в этом чате.",
        reply_markup=main_menu_kb(), parse_mode="HTML",
    )


# ==========================================
# АДМИН
# ==========================================

@dp.message(Command("addbalance"))
async def cmd_addbalance(m: types.Message):
    if m.from_user.id != ADMIN_CHAT_ID:
        return
    parts = (m.text or "").split(maxsplit=2)
    if len(parts) != 3 or not parts[1].isdigit():
        await m.reply("Формат: <code>/addbalance user_id сумма</code>", parse_mode="HTML")
        return
    try:
        tid = int(parts[1])
        amt = round(float(parts[2].replace(",", ".")), 2)
        res = await sheets("credit", user_id=tid, amount=amt, comment="Пополнение админом")
        nb = float(res.get("balance", 0))
        await m.reply(f"✅ <code>{tid}</code> +<b>{format_money(amt)}</b>. Баланс: <b>{format_money(nb)}</b>", parse_mode="HTML")
        try:
            await bot.send_message(tid, f"💎 <b>Баланс пополнен на {format_money(amt)}!</b>\nТекущий: <b>{format_money(nb)}</b>", parse_mode="HTML")
        except Exception:
            pass
    except Exception as exc:
        await m.reply(f"Ошибка: {exc}")


@dp.message(Command("send"))
async def cmd_send(m: types.Message):
    if m.from_user.id != ADMIN_CHAT_ID:
        return
    parts = (m.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await m.reply("Формат: <code>/send user_id текст</code>", parse_mode="HTML")
        return
    try:
        await bot.send_message(int(parts[1]), parts[2], parse_mode="HTML")
        await m.reply("✅ Доставлено.")
    except Exception as exc:
        await m.reply(f"Ошибка: {exc}")


@dp.message(Command("reload"))
async def cmd_reload(m: types.Message):
    if m.from_user.id != ADMIN_CHAT_ID:
        return
    init_catalog_cache()
    await m.reply(f"🔄 Каталог: {len(CATALOG_BY_ID)} услуг, {len(NETWORKS_LIST)} соцсетей.")


@dp.message(F.chat.type == "private")
async def forward_to_admin(m: types.Message):
    if m.from_user.id == ADMIN_CHAT_ID:
        return
    if (m.text or "").startswith("/start"):
        return
    u = m.from_user
    text = m.text or m.caption or "(без текста)"
    try:
        await bot.send_message(
            ADMIN_CHAT_ID,
            f"📩 <b>Сообщение</b>\n👤 {escape(u.full_name)} (@{escape(u.username or '—')})\n"
            f"🆔 <code>{u.id}</code>\n\n{escape(text)}\n\n"
            f"<code>/send {u.id} </code> | <code>/addbalance {u.id} </code>\n#id{u.id}",
            parse_mode="HTML",
        )
        if m.content_type != types.ContentType.TEXT:
            await bot.copy_message(ADMIN_CHAT_ID, m.chat.id, m.message_id)
    except Exception:
        pass


# ==========================================
# REST API
# ==========================================

async def user_info(request):
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=cors_headers())
    try:
        payload = await request.json()
        u = validate_init_data(str(payload.get("initData", "")))
        prof = await sheets("get_user", user_id=int(u["id"]), username=u.get("username", ""))
        return web.json_response({
            "ok": True,
            "balance": float(prof.get("balance", 0)),
            "user": {"id": u["id"], "first_name": u.get("first_name", ""), "username": u.get("username", "")},
        }, headers=cors_headers())
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400, headers=cors_headers())


async def submit_order(request):
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=cors_headers())
    try:
        payload = await request.json()
        u = validate_init_data(str(payload.get("initData", "")))
        o = payload.get("order") or {}
        item = get_service(str(o.get("service", "")))
        if not item:
            raise ValueError("Услуга не найдена")
        qty = int(o.get("quantity", 0))
        link = str(o.get("link", "")).strip()
        res = await execute_provider_order(int(u["id"]), item, link, qty, o.get("comments"), o.get("answer_number"))
        return web.json_response({"ok": True, **res}, headers=cors_headers())
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=500, headers=cors_headers())


async def topup_request(request):
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=cors_headers())
    try:
        payload = await request.json()
        u = validate_init_data(str(payload.get("initData", "")))
        amt = float(payload.get("amount", 0))
        await bot.send_message(ADMIN_CHAT_ID, f"💳 Пополнение: ID {u['id']} на {amt} ₽\n#id{u['id']}")
        return web.json_response({"ok": True}, headers=cors_headers())
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400, headers=cors_headers())


async def on_startup(app):
    global http
    http = ClientSession(timeout=ClientTimeout(total=25))
    await bot.delete_webhook(drop_pending_updates=True)
    app["polling_task"] = asyncio.create_task(dp.start_polling(bot))


async def on_cleanup(app):
    task = app.get("polling_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    if http:
        await http.close()
    await bot.session.close()


server_app = web.Application()
for route, handler in (
    ("/api/user/info", user_info),
    ("/api/order", submit_order),
    ("/api/topup", topup_request),
):
    server_app.router.add_route("OPTIONS", route, handler)
    server_app.router.add_post(route, handler)
server_app.router.add_get("/health", lambda r: web.json_response({"ok": True}))
server_app.on_startup.append(on_startup)
server_app.on_cleanup.append(on_cleanup)

if __name__ == "__main__":
    web.run_app(server_app, host="0.0.0.0", port=PORT)