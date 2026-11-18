import os
os.environ["PYTHONUNBUFFERED"] = "1"

import asyncio
import aiohttp
import json
import threading
import traceback
import pytz
import re
from datetime import datetime
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from flask import Flask
from supabase import create_client, Client

# ===== خواندن تنظیمات از متغیرهای محیطی =====
WC_URL = os.environ.get("WC_URL")
WC_KEY = os.environ.get("WC_KEY")
WC_SECRET = os.environ.get("WC_SECRET")

BALE_TOKEN = os.environ.get("BALE_TOKEN")
BALE_CHANNEL = os.environ.get("BALE_CHANNEL")
PRICE_JSON_URL = os.environ.get("PRICE_JSON_URL")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

BALE_BOT_USERNAME = os.environ.get("BALE_BOT_USERNAME", "")
TELEGRAM_BOT_USERNAME = os.environ.get("TELEGRAM_BOT_USERNAME", "")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

# ===== قفل‌های اجرای همزمان (فقط برای همان تابع) =====
_product_job_lock = asyncio.Lock()
_price_job_lock = asyncio.Lock()

# ===== وب‌سرور =====
app = Flask(__name__)

@app.route("/")
def home():
    return "Behzadgold Bot is running."

def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

# ===== توابع ثبت آمار =====
def log_user_stats(user_id, username, first_name):
    if not supabase: return
    try:
        res = supabase.table("bot_users").select("user_id, request_count").eq("user_id", user_id).execute()
        if res.data:
            current_count = res.data[0]["request_count"]
            supabase.table("bot_users").update({"request_count": current_count + 1, "last_request": "now()"}).eq("user_id", user_id).execute()
        else:
            supabase.table("bot_users").insert({"user_id": user_id, "username": username, "first_name": first_name, "request_count": 1}).execute()
    except Exception as e:
        print(f"❌ [DB] خطا در ثبت آمار: {e}")

def get_sent_history():
    if not supabase: return set()
    try:
        response = supabase.table("last_orders").select("sent_history").eq("site_name", "behzadgold_bot_sent_history").execute()
        if response.data and response.data[0].get("sent_history"):
            return set(json.loads(str(response.data[0]["sent_history"])))
        return set()
    except Exception as e:
        print(f"⚠️ [DB] خطا در خواندن history: {e}")
        return set()

def save_sent_history(history_set):
    if not supabase:
        print("⚠️ [DB] Supabase تنظیم نشده — history ذخیره نمی‌شود!")
        return False
    try:
        history_str = json.dumps(list(history_set))
        supabase.table("last_orders").update({"sent_history": history_str}).eq("site_name", "behzadgold_bot_sent_history").execute()
        print(f"💾 [DB] history ذخیره شد ({len(history_set)} مورد)")
        return True
    except Exception as e:
        print(f"❌ [DB] خطا در ذخیره history: {e}")
        return False

def get_out_of_stock():
    if not supabase: return set()
    try:
        response = supabase.table("last_orders").select("sent_history").eq("site_name", "behzadgold_bot_out_of_stock").execute()
        if response.data and response.data[0].get("sent_history"):
            return set(json.loads(str(response.data[0]["sent_history"])))
        return set()
    except Exception as e:
        print(f"⚠️ [DB] خطا در خواندن out_of_stock: {e}")
        return set()

def save_out_of_stock(out_set):
    if not supabase: return
    try:
        history_str = json.dumps(list(out_set))
        supabase.table("last_orders").update({"sent_history": history_str}).eq("site_name", "behzadgold_bot_out_of_stock").execute()
    except Exception as e:
        print(f"❌ [DB] خطا در ذخیره out_of_stock: {e}")

# ===== ارسال به بله =====
async def send_to_bale(chat_id, text, photo_url=None, reply_markup=None, title=""):
    base_url = f"https://tapi.bale.ai/bot{BALE_TOKEN}"
    data = {"chat_id": chat_id}
    if photo_url:
        data["photo"] = photo_url
        data["caption"] = text[:1024]
        url = f"{base_url}/sendPhoto"
    else:
        data["text"] = text[:4096]
        url = f"{base_url}/sendMessage"
    if reply_markup:
        data["reply_markup"] = reply_markup

    for attempt in range(4):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=data, timeout=20) as resp:
                    if resp.status == 200:
                        print(f"✅ {title} به بله ارسال شد.")
                        return True
                    err = await resp.text()
                    print(f"❌ خطا در ارسال {title} به بله ({resp.status}): {err[:200]}")
        except Exception as e:
            print(f"❌ خطای شبکه در ارسال {title} به بله ({e})")
        await asyncio.sleep(5)

    print(f"❌ {title}: پس از ۴ تلاش به بله ارسال نشد.")
    return False

# ===== ارسال متن/عکس (URL) به تلگرام =====
async def send_to_telegram(chat_id, text, photo_url=None, reply_markup=None, title=""):
    if not TELEGRAM_TOKEN or not chat_id:
        print("⚠️ [TELEGRAM] توکن یا Chat ID تنظیم نشده است.")
        return False

    base_url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

    if photo_url:
        url = f"{base_url}/sendPhoto"
        data = {"chat_id": chat_id, "photo": photo_url, "caption": text[:1024], "parse_mode": "Markdown"}
    else:
        url = f"{base_url}/sendMessage"
        data = {"chat_id": chat_id, "text": text[:4096], "parse_mode": "Markdown"}

    if reply_markup:
        data["reply_markup"] = reply_markup

    for attempt in range(4):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=data, timeout=20) as resp:
                    if resp.status == 200:
                        print(f"✅ {title} به تلگرام ارسال شد.")
                        return True
                    err = await resp.text()
                    print(f"❌ خطا در ارسال {title} به تلگرام ({resp.status}): {err[:300]}")
                    if ("parse" in err.lower() or "entity" in err.lower()) and "parse_mode" in data:
                        del data["parse_mode"]
                        print("⚠️ تلاش مجدد بدون parse_mode...")
                        continue
        except Exception as e:
            print(f"❌ خطای شبکه در ارسال {title} به تلگرام ({e})")
        await asyncio.sleep(5)

    print(f"❌ {title}: پس از ۴ تلاش به تلگرام ارسال نشد.")
    return False

# ===== دانلود عکس و ارسال به صورت فایل (multipart) به تلگرام =====
async def send_photo_to_telegram(chat_id, text, photo_url, title=""):
    if not TELEGRAM_TOKEN or not chat_id:
        return False

    base_url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

    image_bytes = None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(photo_url, headers=HEADERS, timeout=30) as img_resp:
                if img_resp.status == 200:
                    image_bytes = await img_resp.read()
                    print(f"📥 عکس {title} دانلود شد ({len(image_bytes)} بایت)")
                else:
                    print(f"❌ دانلود عکس ناموفق ({img_resp.status}) برای {title}")
    except Exception as e:
        print(f"❌ خطای دانلود عکس {title}: {e}")

    if not image_bytes:
        return await send_to_telegram(chat_id, text, photo_url=None, title=f"{title} (بدون عکس)")

    for attempt in range(3):
        form = aiohttp.FormData()
        form.add_field('chat_id', str(chat_id))
        form.add_field('caption', text[:1024])
        form.add_field('parse_mode', 'Markdown')
        form.add_field('photo', image_bytes, filename='photo.jpg', content_type='image/jpeg')

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(f"{base_url}/sendPhoto", data=form, timeout=60) as resp:
                    if resp.status == 200:
                        print(f"✅ {title} (عکس فایل) به تلگرام ارسال شد.")
                        return True
                    err = await resp.text()
                    print(f"❌ تلگرام ({resp.status}) برای {title}: {err[:300]}")
                    if "parse" in err.lower() or "entity" in err.lower():
                        form2 = aiohttp.FormData()
                        form2.add_field('chat_id', str(chat_id))
                        form2.add_field('caption', text[:1024])
                        form2.add_field('photo', image_bytes, filename='photo.jpg', content_type='image/jpeg')
                        async with aiohttp.ClientSession() as s2:
                            async with s2.post(f"{base_url}/sendPhoto", data=form2, timeout=60) as r2:
                                if r2.status == 200:
                                    print(f"✅ {title} (بدون فرمت) به تلگرام ارسال شد.")
                                    return True
                                err2 = await r2.text()
                                print(f"❌ تلگرام بدون فرمت ({r2.status}): {err2[:300]}")
        except Exception as e:
            print(f"❌ خطای شبکه تلگرام (multipart): {e}")
        await asyncio.sleep(3)

    print(f"❌ {title}: عکس پس از ۳ تلاش به تلگرام ارسال نشد.")
    return False

# ===== قیمت طلا =====
async def get_gold_price_text():
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(PRICE_JSON_URL, headers=HEADERS, timeout=15) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return (
                        f"📊 *قیمت لحظه‌ای طلا و سکه*\n\n"
                        f"🔹 هر گرم طلای ۱۸ عیار: *{data.get('Geram18', '—')}* تومان\n"
                        f"🔹 هر گرم طلای آب شده: *{data.get('ForushAbshode', '—')}* تومان\n\n"
                        f"🟠 سکه امامی جدید: *{data.get('Tamam', '—')}* تومان\n"
                        f"🟠 سکه نیم بهار آزادی: *{data.get('Nim', '—')}* تومان\n"
                        f"🟠 سکه ربع بهار آزادی: *{data.get('Rob', '—')}* تومان\n"
                        f"🟠 سکه تمام طرح قدیم: *{data.get('SekeGhadim', '—')}* تومان\n\n"
                        f"🌍 اونس جهانی طلا: *{data.get('Ons', '—')}* دلار\n\n"
                        f"📅 تاریخ: {data.get('Date', '—')} - {data.get('Time', '—')}"
                    )
    except Exception as e:
        print(f"❌ خطا در دریافت قیمت: {e}")
    return "❌ خطا در دریافت قیمت طلا."

async def send_gold_price():
    if _price_job_lock.locked():
        print("⏭️ [JOB] جاب قیمت هنوز در حال اجراست — این اجرا رد شد.")
        return
    async with _price_job_lock:
        text = await get_gold_price_text()

        bale_btns = [[{"text": "🤖 دریافت قیمت لحظه‌ای از ربات", "url": f"https://ble.ir/{BALE_BOT_USERNAME}"}]] if BALE_BOT_USERNAME else None
        bale_markup = {"inline_keyboard": bale_btns} if bale_btns else None

        tg_btns = [[{"text": "🤖 دریافت قیمت لحظه‌ای از ربات", "url": f"https://t.me/{TELEGRAM_BOT_USERNAME}"}]] if TELEGRAM_BOT_USERNAME else None
        tg_markup = {"inline_keyboard": tg_btns} if tg_btns else None

        await send_to_bale(BALE_CHANNEL, text, reply_markup=bale_markup, title="قیمت طلا")
        await send_to_telegram(TELEGRAM_CHAT_ID, text, reply_markup=tg_markup, title="قیمت طلا")

# ===== محصولات =====
async def fetch_products(params):
    url = f"{WC_URL}/wp-json/wc/v3/products"
    final_params = {"consumer_key": WC_KEY, "consumer_secret": WC_SECRET}
    final_params.update(params)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=final_params, headers=HEADERS, timeout=15) as resp:
                if resp.status == 200:
                    return await resp.json()
                else:
                    print(f"⚠️ fetch_products status={resp.status} params={params}")
    except Exception as e:
        print(f"❌ خطای fetch_products: {e}")
    return []

async def fetch_variations(product_id):
    url = f"{WC_URL}/wp-json/wc/v3/products/{product_id}/variations"
    params = {"per_page": 100, "consumer_key": WC_KEY, "consumer_secret": WC_SECRET}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, headers=HEADERS, timeout=15) as resp:
                if resp.status == 200:
                    return await resp.json()
    except:
        pass
    return []

async def format_and_send_product(p):
    name = p.get("name", "بدون نام")
    price = p.get("price", "0")
    permalink = p.get("permalink", "")
    p_type = p.get("type", "simple")

    all_features = []
    weight_str = ""

    if p_type == "variable":
        variations = await fetch_variations(p["id"])
        weights = set()
        for v in variations:
            for attr in v.get("attributes", []):
                if attr.get("name") == "وزن" or attr.get("option"):
                    weights.add(attr.get("option"))
        if weights:
            weights_str = "، ".join(sorted(list(weights)))
            weight_str = f"⚖️ موجود در وزن‌های: {weights_str}"
    else:
        for attr in p.get("attributes", []):
            attr_name = attr.get("name", "")
            options = attr.get("options", [])

            if attr_name in ["عیار", "اجرت"]:
                continue

            if options and attr_name not in ("وزن",):
                all_features.append(f"🔹 {attr_name}: {options[0]}")
            elif options and attr_name == "وزن":
                weight_str = f"⚖️ وزن: {options[0]}"

    short_desc_raw = p.get("short_description", "")
    short_desc_clean = re.sub('<[^<]+?>', '', short_desc_raw).strip()

    gold_price = "—"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(PRICE_JSON_URL, headers=HEADERS, timeout=10) as resp:
                if resp.status == 200:
                    g_data = await resp.json()
                    gold_price = g_data.get("Geram18", "—")
    except:
        pass

    text = f"✨ *{name}* ✨\n\n"

    if weight_str:
        text += f"*{weight_str}*\n\n"
    text += "✅ فروش با فاکتور رسمی\n✅ امکان خرید در 4 قسط با اسنپ‌پی\n✅ تخفیف 12 درصدی برای خرید نقدی\n\n"
    if all_features:
        text += "📋 *مشخصات:*\n" + "\n".join(all_features) + "\n\n"

    if short_desc_clean:
        text += f"*{short_desc_clean}*\n\n"

    text += f"💰 قیمت: {price} تومان\n📈 (این قیمت با طلای {gold_price} تومان محاسبه شده است)\n\n"
    text += (
        f"🏢 *آدرس فروشگاه:*\n"
        f"ساوه، خیابان سوم شعبان، پاساژ سامان، پلاک ۸\n"
        f"☎️ تلفن : 42226350 (086)\n\n"
        f"🔗 [مشاهده محصول در سایت]({permalink})"
    )

    images = p.get("images", [])
    photo_url = images[0]["src"] if images else None

    title = f"محصول {name}"
    print(f"📏 طول متن محصول «{name}»: {len(text)} کاراکتر | عکس: {'دارد' if photo_url else 'ندارد'}")

    await send_to_bale(BALE_CHANNEL, text, photo_url=photo_url, title=title)

    if photo_url:
        ok = await send_photo_to_telegram(TELEGRAM_CHAT_ID, text, photo_url, title=title)
        if not ok:
            await send_to_telegram(TELEGRAM_CHAT_ID, text, photo_url=None, title=f"{title} (متن تنها)")
    else:
        await send_to_telegram(TELEGRAM_CHAT_ID, text, title=title)

    return True

# ===== انتخاب یک محصول ارسال‌نشده از صف (محصول جدید یا موجود‌شده) =====
async def find_next_product_to_send(history, out_of_stock):
    """
    اول محصولات جدید (publish و instock و در history نیستند) را جستجو می‌کند.
    اگر محصول جدیدی نبود، محصولات out-of-stock که دوباره موجود شده‌اند را بررسی می‌کند.
    در هر اجرا فقط یک محصول برمی‌گرداند تا در صف پشت هم ارسال شوند.
    """

    # --- مرحله 1: محصولات جدید ---
    page = 1
    while page <= 50:
        batch = await fetch_products({"per_page": 100, "page": page, "orderby": "id", "order": "desc", "status": "publish"})
        if not batch:
            break

        for p in batch:
            if p.get("status") != "publish":
                continue
            if p.get("stock_status") == "outofstock":
                out_of_stock.add(p["id"])
                continue
            if p["id"] in history:
                continue

            return p  # اولین محصول جدید
        page += 1

    # --- مرحله 2: محصولات out-of-stock که دوباره موجود شده‌اند ---
    if out_of_stock:
        # به صورت دسته‌ای (حداکثر 100 تایی) از ووکامرس بخوان
        ids = list(out_of_stock)
        for i in range(0, len(ids), 100):
            chunk = ids[i:i+100]
            batch = await fetch_products({"include": ",".join(str(x) for x in chunk), "status": "publish"})
            for p in batch:
                if p.get("stock_status") != "outofstock" and p["id"] not in history:
                    return p  # اولین محصول موجود‌شده

    return None

async def check_and_send_products():
    if _product_job_lock.locked():
        print("⏭️ [JOB] جاب محصولات هنوز در حال اجراست — این اجرا رد شد.")
        return
    async with _product_job_lock:
        print("⏳ [JOB] مکث ۳۰ ثانیه‌ای برای جلوگیری از تداخل...")
        await asyncio.sleep(30)

        history = get_sent_history()
        out_of_stock = get_out_of_stock()

        # پیدا کردن یک محصول از صف (جدید یا موجود‌شده)
        unsent = await find_next_product_to_send(history, out_of_stock)

        # ذخیره وضعیت out-of-stock (چه محصولی پیدا شد چه نشد)
        save_out_of_stock(out_of_stock)

        if not unsent:
            print("ℹ️ [JOB] محصولی در صف ارسال پیدا نشد.")
            return

        print(f"📦 [JOB] محصول انتخاب‌شده: {unsent.get('name')} (ID: {unsent['id']})")
        success = await format_and_send_product(unsent)

        if success:
            history.add(unsent["id"])
            out_of_stock.discard(unsent["id"])  # از لیست out-of-stock خارج شد
            saved = save_sent_history(history)
            save_out_of_stock(out_of_stock)
            if saved:
                print(f"✅ [JOB] محصول {unsent['id']} ثبت شد.")
            else:
                print(f"⚠️ [JOB] محصول {unsent['id']} ارسال شد ولی در DB ثبت نشد! ممکن است دوباره ارسال شود.")

# ===== ربات بله (Polling) =====
async def bale_polling():
    offset = 0
    base_url = f"https://tapi.bale.ai/bot{BALE_TOKEN}"
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{base_url}/getUpdates", params={"offset": offset}, timeout=15) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("ok"):
                            for upd in data.get("result", []):
                                offset = upd["update_id"] + 1
                                if "message" in upd:
                                    msg = upd["message"]
                                    chat_id = msg["chat"]["id"]
                                    user = msg.get("from", {})

                                    log_user_stats(chat_id, user.get("username"), user.get("first_name"))

                                    if msg.get("text") == "/start":
                                        keyboard = {"inline_keyboard": [[{"text": "💰 قیمت لحظه‌ای طلا", "callback_data": "get_live_gold"}]]}
                                        await send_to_bale(chat_id, "سلام! برای دریافت قیمت لحظه‌ای طلا روی دکمه زیر بزنید:", reply_markup=keyboard, title="پیام استارت")
                                elif "callback_query" in upd:
                                    cb = upd["callback_query"]
                                    chat_id = cb["message"]["chat"]["id"]
                                    user = cb.get("from", {})

                                    log_user_stats(chat_id, user.get("username"), user.get("first_name"))

                                    async with session.post(f"{base_url}/answerCallbackQuery", json={"callback_query_id": cb["id"]}) as ans: pass
                                    if cb["data"] == "get_live_gold":
                                        text = await get_gold_price_text()
                                        keyboard = {"inline_keyboard": [[{"text": "🔄 به‌روزرسانی قیمت", "callback_data": "get_live_gold"}]]}
                                        await send_to_bale(chat_id, text, reply_markup=keyboard, title="قیمت طلا (دکمه)")
        except asyncio.TimeoutError: pass
        except Exception as e: pass
        await asyncio.sleep(2)

# ===== ربات تلگرام (Polling) =====
async def telegram_polling():
    offset = 0
    base_url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{base_url}/getUpdates", params={"offset": offset, "timeout": 15}) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("ok"):
                            for upd in data.get("result", []):
                                offset = upd["update_id"] + 1
                                if "message" in upd:
                                    msg = upd["message"]
                                    chat_id = msg["chat"]["id"]
                                    user = msg.get("from", {})

                                    log_user_stats(chat_id, user.get("username"), user.get("first_name"))

                                    if msg.get("text", "").startswith("/start"):
                                        keyboard = {"inline_keyboard": [[{"text": "💰 قیمت لحظه‌ای طلا", "callback_data": "get_live_gold_telegram"}]]}
                                        await send_to_telegram(chat_id, "سلام! برای دریافت قیمت لحظه‌ای طلا روی دکمه زیر بزنید:", title="پیام استارت")
                                        data_msg = {"chat_id": chat_id, "text": "لطفا یکی از گزینه‌های زیر را انتخاب کنید:", "reply_markup": keyboard}
                                        async with session.post(f"{base_url}/sendMessage", json=data_msg) as r: pass

                                elif "callback_query" in upd:
                                    cb = upd["callback_query"]
                                    chat_id = cb["message"]["chat"]["id"]
                                    user = cb.get("from", {})

                                    log_user_stats(chat_id, user.get("username"), user.get("first_name"))

                                    async with session.post(f"{base_url}/answerCallbackQuery", json={"callback_query_id": cb["id"]}) as ans: pass

                                    if cb["data"] == "get_live_gold_telegram":
                                        text = await get_gold_price_text()
                                        keyboard = {"inline_keyboard": [[{"text": "🔄 به‌روزرسانی قیمت", "callback_data": "get_live_gold_telegram"}]]}
                                        data_msg = {"chat_id": chat_id, "text": text, "reply_markup": keyboard, "parse_mode": "Markdown"}
                                        async with session.post(f"{base_url}/sendMessage", json=data_msg) as r: pass
                                        print("✅ قیمت طلا (دکمه) به تلگرام ارسال شد.")
        except asyncio.TimeoutError: pass
        except Exception as e: pass
        await asyncio.sleep(2)

# ===== اجرا =====
async def main():
    if os.environ.get("PORT"):
        threading.Thread(target=run_web_server, daemon=True).start()

    tehran_tz = pytz.timezone('Asia/Tehran')
    scheduler = AsyncIOScheduler(timezone=tehran_tz)

    # فقط ۹ تا ۲۳ هر ۲ ساعت — بدون نیمه‌شب
    scheduler.add_job(
        send_gold_price, 'cron', hour='9-23/2', minute='0',
        max_instances=1, coalesce=True, misfire_grace_time=60
    )
    scheduler.add_job(
        check_and_send_products, 'cron', hour='9-23/2', minute='0',
        max_instances=1, coalesce=True, misfire_grace_time=60
    )

    scheduler.start()

    asyncio.create_task(bale_polling())
    if TELEGRAM_TOKEN:
        asyncio.create_task(telegram_polling())

    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"❌ خطای اصلی: {e}")
        traceback.print_exc()
