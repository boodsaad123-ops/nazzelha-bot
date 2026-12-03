import asyncio, base64, logging, os, re, shutil, tempfile, time
from collections import defaultdict, deque

import yt_dlp
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import CommandStart, Command
from aiogram.types import FSInputFile, Message

TOKEN = os.environ["BOT_TOKEN"]
MAX_BYTES = 49 * 1024 * 1024          # حد تليجرام للبوتات 50MB
RATE_COUNT, RATE_WINDOW = 5, 600      # 5 تحميلات كل 10 دقائق لكل مستخدم
MAX_PARALLEL = int(os.getenv("MAX_PARALLEL", "2"))
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip()}

URL_RE = re.compile(r"https?://[^\s<>\"']+")
SUPPORTED = re.compile(
    r"(tiktok\.com|instagram\.com|facebook\.com|fb\.watch|fb\.com|youtube\.com|youtu\.be)", re.I)

# أفضل جودة أولاً (h264 عشان يشتغل في تليجرام)، وبعدها نقلل الجودة لو الحجم كبير
BEST = "bv*[vcodec^=avc1]+ba[ext=m4a]/b[vcodec^=avc1]/bv*+ba/b"
LADDER = [None, 720, 480, 360, 240]

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("vidbot")

# ملف الكوكيز اختياري (يساعد مع يوتيوب وانستغرام)
COOKIES = None
if os.getenv("COOKIES_B64"):
    COOKIES = "/tmp/cookies.txt"
    with open(COOKIES, "wb") as f:
        f.write(base64.b64decode(os.environ["COOKIES_B64"]))

history = defaultdict(deque)
busy = set()
sem = asyncio.Semaphore(MAX_PARALLEL)


def rate_ok(uid):
    now = time.time()
    q = history[uid]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_COUNT:
        return False, int(RATE_WINDOW - (now - q[0])) // 60 + 1
    q.append(now)
    return True, 0


def fmt_for(height):
    if height is None:
        return BEST
    h = f"[height<={height}]"
    return (f"bv*{h}[vcodec^=avc1]+ba[ext=m4a]/b{h}[vcodec^=avc1]/bv*{h}+ba/b{h}/w")


def download_sync(url, outdir):
    """يرجع (مسار الملف، معلومات) أو يرمي استثناء."""
    last_err = None
    for height in LADDER:
        for f in os.listdir(outdir):
            os.remove(os.path.join(outdir, f))
        opts = {
            "format": fmt_for(height),
            "merge_output_format": "mp4",
            "outtmpl": os.path.join(outdir, "v.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": 400 * 1024 * 1024,
            "socket_timeout": 30,
            "retries": 3,
        }
        if COOKIES:
            opts["cookiefile"] = COOKIES
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as e:
            last_err = e
            if height is None:
                raise
            continue
        files = [f for f in os.listdir(outdir) if not f.endswith((".part", ".ytdl"))]
        if not files:
            continue
        path = os.path.join(outdir, files[0])
        if os.path.getsize(path) <= MAX_BYTES:
            return path, info, height
    if last_err:
        raise last_err
    raise TooBig()


class TooBig(Exception):
    pass


def explain(e):
    s = str(e).lower()
    if isinstance(e, TooBig):
        return "الفيديو كبير جداً حتى بأقل جودة، تليجرام مش بيسمح بأكتر من 50 ميجا 😕"
    if any(k in s for k in ("private", "login", "log in", "sign in", "cookies", "age", "restricted", "authentication")):
        return "الفيديو ده خاص أو محتاج تسجيل دخول، مقدرش أحمله 🔒"
    if any(k in s for k in ("unavailable", "not available", "removed", "deleted", "404", "does not exist", "no video")):
        return "الفيديو ده اتحذف أو مش متاح 🚫"
    if "unsupported url" in s:
        return "الرابط ده مش مدعوم. ابعت رابط من تيك توك أو انستجرام أو فيسبوك أو يوتيوب."
    if "sign in to confirm" in s or "bot" in s:
        return "يوتيوب منع السيرفر مؤقتاً. جرب تاني بعد شوية."
    return "حصلت مشكلة وأنا بحمل الفيديو. جرب تاني أو ابعت رابط تاني."


dp = Dispatcher()


@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(
        "أهلاً! 👋\nابعتلي رابط فيديو من:\n"
        "• تيك توك (من غير علامة مائية)\n• انستجرام (ريلز وبوستات)\n"
        "• فيسبوك (فيديوهات وريلز)\n• يوتيوب\n\nوأنا هبعتهولك بأعلى جودة ✨")


@dp.message(Command("help"))
async def help_(m: Message):
    await m.answer("ابعت أي رابط فيديو وأنا أحمله. لو الفيديو أكبر من 50 ميجا بقلل الجودة تلقائياً.\n"
                   f"الحد: {RATE_COUNT} فيديوهات كل {RATE_WINDOW // 60} دقائق.")


@dp.message(F.text)
async def handle(m: Message):
    if ALLOWED and m.from_user.id not in ALLOWED:
        return
    urls = [u.rstrip(".,)") for u in URL_RE.findall(m.text)]
    urls = [u for u in urls if SUPPORTED.search(u)]
    if not urls:
        if URL_RE.search(m.text):
            await m.reply("الرابط ده مش مدعوم. ابعت رابط من تيك توك أو انستجرام أو فيسبوك أو يوتيوب.")
        elif m.chat.type == "private":
            await m.reply("ابعتلي رابط فيديو 🔗")
        return
    uid = m.from_user.id
    if uid in busy:
        await m.reply("استنى لما الفيديو الحالي يخلص ⏳")
        return
    ok, wait = rate_ok(uid)
    if not ok:
        await m.reply(f"كتر الطلبات. جرب تاني بعد {wait} دقيقة ⏳")
        return
    busy.add(uid)
    try:
        for url in urls[:3]:
            await process(m, url)
    finally:
        busy.discard(uid)


async def process(m: Message, url: str):
    status = await m.reply("جاري التحميل... ⏳")
    tmp = tempfile.mkdtemp(prefix="vid_")
    try:
        async with sem:
            path, info, height = await asyncio.to_thread(download_sync, url, tmp)
        await status.edit_text("جاري الرفع... 📤")
        cap = (info.get("title") or "")[:200]
        if height:
            cap += f"\n(اتقللت الجودة لـ {height}p عشان حد تليجرام)"
        try:
            await m.reply_video(FSInputFile(path), caption=cap or None,
                                duration=int(info.get("duration") or 0) or None,
                                width=info.get("width"), height=info.get("height"),
                                supports_streaming=True)
        except Exception:
            log.exception("send_video failed, trying document")
            await m.reply_document(FSInputFile(path), caption=cap or None)
        await status.delete()
    except Exception as e:
        log.warning("failed %s: %s", url, e)
        await status.edit_text(explain(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def main():
    bot = Bot(TOKEN, session=AiohttpSession(timeout=600))
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
