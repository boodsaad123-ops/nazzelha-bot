import aiohttp, asyncio, base64, logging, os, re, shutil, tempfile, time
from collections import defaultdict, deque

import yt_dlp
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import CommandStart, Command
from aiogram.types import (CallbackQuery, InputMediaPhoto, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

TOKEN = os.environ["BOT_TOKEN"]
MAX_BYTES = 49 * 1024 * 1024          # حد تليجرام للبوتات 50MB
RATE_COUNT, RATE_WINDOW = 5, 600      # 5 تحميلات كل 10 دقائق لكل مستخدم
MAX_PARALLEL = int(os.getenv("MAX_PARALLEL", "2"))
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip()}

URL_RE = re.compile(r"https?://[^\s<>\"']+")
SUPPORTED = re.compile(
    r"(tiktok\.com|facebook\.com|fb\.watch|fb\.com)", re.I)
DROPPED = re.compile(r"(instagram\.com|instagr\.am|youtube\.com|youtu\.be)", re.I)
ONLY_MSG = "للأسف دلوقتي البوت بيحمّل من فيسبوك وتيك توك بس 🙏\nابعتلي رابط من واحد منهم وأنا أحمله فوراً"

# أفضل جودة أولاً (h264 عشان يشتغل في تليجرام)، وبعدها نقلل الجودة لو الحجم كبير
BEST = "bv*[vcodec^=avc1]+ba[ext=m4a]/b[vcodec^=avc1]/bv*+ba/b"
LADDER = [None, 720, 480, 360, 240]
# للفيديوهات الطويلة: نسخة صغيرة H.264 (من غير AV1/VP9) وبنقسمها أجزاء
LONG = "sd/b[height<=480][vcodec!*=av01][vcodec!*=vp09]/bv*[height<=360][vcodec^=avc1]+ba/w[ext=mp4]/w"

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


def pick_video(outdir):
    """يرجع الملف اللي فيه فيديو فعلاً (مش صوت بس)، وإلا None."""
    import subprocess
    for f in sorted(os.listdir(outdir)):
        if f.endswith((".part", ".ytdl")):
            continue
        p = os.path.join(outdir, f)
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=codec_name", "-of", "csv=p=0", p],
                           capture_output=True, text=True)
        if r.stdout.strip():
            return p
        log.info("skipping file without video stream: %s", f)
    return None


def download_sync(url, outdir):
    """يرجع (مسار الملف، معلومات) أو يرمي استثناء."""
    pre_opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30}
    if COOKIES:
        pre_opts["cookiefile"] = COOKIES
    try:
        with yt_dlp.YoutubeDL(pre_opts) as ydl:
            pre = ydl.extract_info(url, download=False)
    except Exception:
        pre = None
    if pre and (pre.get("duration") or 0) > LONG_SECS:
        raise LongVideo()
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
            "max_filesize": 150 * 1024 * 1024,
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
            log.info("ladder %s failed: %s", height, str(e)[:150])
            continue
        path = pick_video(outdir)
        if not path:
            continue
        if os.path.getsize(path) <= MAX_BYTES:
            return path, info, height
    # فيديو طويل/كبير: ننزل نسخة H.264 صغيرة وبنقسمها أجزاء
    for f in os.listdir(outdir):
        os.remove(os.path.join(outdir, f))
    opts = {
        "format": LONG,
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
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    found = pick_video(outdir)
    if found:
        return found, info, None
    if last_err:
        raise last_err
    raise TooBig()


def download_audio_sync(url, outdir):
    opts = {
        "format": "ba/b",
        "outtmpl": os.path.join(outdir, "a.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": 400 * 1024 * 1024,
        "socket_timeout": 30,
        "retries": 3,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                            "preferredquality": "192"}],
    }
    if COOKIES:
        opts["cookiefile"] = COOKIES
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = [f for f in os.listdir(outdir) if f.endswith(".mp3")]
    if not files:
        raise RuntimeError("no audio")
    path = os.path.join(outdir, files[0])
    if os.path.getsize(path) > MAX_BYTES:
        raise TooBig()
    return path, info


async def run_ffmpeg(*args):
    p = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-loglevel", "error", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await p.communicate()
    if p.returncode != 0:
        raise RuntimeError(err.decode(errors="ignore")[-300:])


class TooBig(Exception):
    pass


class LongVideo(Exception):
    pass


LONG_SECS = 900          # أطول من 15 دقيقة: نحوله على أجزاء بجودة 480p
PART_SECS = 420          # كل جزء 7 دقايق (حوالي 40MB)
MAX_LONG_SECS = 4 * 3600


async def split_video(path, outdir):
    """يقسم فيديو كبير لأجزاء كل جزء أقل من 50MB (من غير إعادة ترميز)."""
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration,size", "-of", "default=nw=1",
        path, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await p.communicate()
    kv = dict(l.split("=", 1) for l in out.decode().split() if "=" in l)
    try:
        dur, size = float(kv["duration"]), float(kv["size"])
    except (KeyError, ValueError):
        raise TooBig()
    n = int(size // (MAX_BYTES * 0.75)) + 1
    if n > 12 or dur <= 0:
        raise TooBig()
    seg = max(20, int(dur / n) + 2)
    await run_ffmpeg("-i", path, "-map", "0", "-c", "copy", "-f", "segment",
                     "-segment_time", str(seg), "-reset_timestamps", "1",
                     "-segment_format_options", "movflags=+faststart",
                     os.path.join(outdir, "part%02d.mp4"))
    parts = sorted(os.path.join(outdir, f) for f in os.listdir(outdir)
                   if f.startswith("part") and f.endswith(".mp4"))
    if not parts or any(os.path.getsize(x) > MAX_BYTES for x in parts):
        raise TooBig()
    log.info("split into %d parts", len(parts))
    return parts


def probe_video(path):
    import subprocess
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:format=duration", "-of", "default=nw=1", path],
                       capture_output=True, text=True)
    kv = dict(l.split("=", 1) for l in r.stdout.split() if "=" in l)
    try:
        return int(kv["width"]), int(kv["height"]), int(float(kv["duration"]))
    except (KeyError, ValueError):
        return None, None, None


def stream_info(url):
    opts = {"format": "bv*[height<=540]+ba/b[height<=540]/bv*+ba/b", "quiet": True,
            "no_warnings": True, "noplaylist": True, "socket_timeout": 30}
    if COOKIES:
        opts["cookiefile"] = COOKIES
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


async def stream_parts(m: Message, url, outdir):
    """فيديو طويل: ffmpeg يقرأ من الرابط مباشرة ويحول لـ 480p H.264 ويقسمه أجزاء، ونبعت كل جزء أول ما يخلص."""
    info = await asyncio.to_thread(stream_info, url)
    dur = info.get("duration") or 0
    if dur > MAX_LONG_SECS:
        raise TooBig()
    fmts = info.get("requested_formats") or [info]
    args = []
    for f in fmts:
        hdr = "".join(f"{k}: {v}\r\n" for k, v in (f.get("http_headers") or {}).items())
        args += ["-headers", hdr, "-reconnect", "1", "-reconnect_streamed", "1",
                 "-reconnect_delay_max", "5", "-i", f["url"]]
    if len(fmts) == 2:
        args += ["-map", "0:v:0", "-map", "1:a:0"]
    else:
        args += ["-map", "0:v:0", "-map", "0:a:0?"]
    vf = ("scale='if(gt(iw,ih),-2,min(480,iw))':'if(gt(iw,ih),min(480,ih),-2)',format=yuv420p")
    args += ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
             "-maxrate", "700k", "-bufsize", "1400k", "-threads", "2",
             "-c:a", "aac", "-b:a", "64k", "-ac", "2",
             "-force_key_frames", f"expr:gte(t,n_forced*{PART_SECS})",
             "-f", "segment", "-segment_time", str(PART_SECS), "-reset_timestamps", "1",
             "-segment_format_options", "movflags=+faststart",
             os.path.join(outdir, "part%03d.mp4")]
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-loglevel", "error", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    err_task = asyncio.create_task(proc.stderr.read())
    title = (info.get("title") or "")[:150]
    total = max(1, -(-int(dur) // PART_SECS)) if dur else None
    sent = 0
    done = set()
    started = time.time()

    async def send_ready(final):
        nonlocal sent
        parts = sorted(f for f in os.listdir(outdir) if f.startswith("part") and f.endswith(".mp4"))
        ready = parts if final else parts[:-1]
        for f in ready:
            if f in done:
                continue
            done.add(f)
            p = os.path.join(outdir, f)
            if os.path.getsize(p) < 1000:
                continue
            w, h, d = probe_video(p)
            sent += 1
            label = f"الجزء {sent}" + (f" من {total}" if total else "")
            await m.answer_video(FSInputFile(p), caption=f"{title}\n{label}"[:1000],
                                 width=w, height=h, duration=d, supports_streaming=True)
            os.remove(p)

    try:
        while proc.returncode is None:
            if time.time() - started > 3 * 3600:
                proc.kill()
                raise RuntimeError("timeout")
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            await send_ready(False)
        err = (await err_task).decode(errors="ignore")[-300:]
        await send_ready(True)
        if proc.returncode != 0 and sent == 0:
            raise RuntimeError(err)
        if proc.returncode != 0:
            await m.answer("حصلت مشكلة في آخر الفيديو، الأجزاء اللي فوق هي اللي قدرت أحملها.")
    finally:
        if proc.returncode is None:
            proc.kill()


async def make_compatible(path, outdir):
    """يتأكد إن الفيديو H.264 + yuv420p عشان يشتغل على أي موبايل، وإلا يحوله."""
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=codec_name,pix_fmt", "-of", "csv=p=0", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await p.communicate()
    info = out.decode().strip()
    log.info("video stream: %s", info)
    if info.startswith("h264,yuv420p"):
        return path
    if os.path.getsize(path) > MAX_BYTES * 2:
        raise TooBig()
    new = os.path.join(outdir, "fixed.mp4")
    await run_ffmpeg("-i", path, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264",
                     "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", new)
    if os.path.getsize(new) > MAX_BYTES:
        raise TooBig()
    return new


def explain(e):
    s = str(e).lower()
    if isinstance(e, TooBig):
        return "الفيديو كبير جداً حتى بأقل جودة، تليجرام مش بيسمح بأكتر من 50 ميجا 😕"
    if any(k in s for k in ("private", "login", "log in", "sign in", "cookies", "age-restricted", "restricted", "authentication")):
        return "الفيديو ده خاص أو محتاج تسجيل دخول، مقدرش أحمله 🔒"
    if any(k in s for k in ("unavailable", "not available", "removed", "deleted", "404", "does not exist", "no video")):
        return "الفيديو ده اتحذف أو مش متاح 🚫"
    if "unsupported url" in s:
        return "الرابط ده مش مدعوم. ابعت رابط من تيك توك أو فيسبوك."
    return "حصلت مشكلة وأنا بحمل الفيديو. جرب تاني أو ابعت رابط تاني."


dp = Dispatcher()


@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(
        "أهلاً! 👋\nابعتلي رابط فيديو من:\n"
        "• تيك توك (من غير علامة مائية)\n"
        "• فيسبوك (فيديوهات وريلز)\n\nتختار فيديو بأعلى جودة أو صوت MP3 ✨\n"
        "وسلايد شو تيك توك (صور + أغنية) تاخده صور وأغنية أو فيديو واحد 🎞\nوكمان: ابعت صورة + ملف صوت وأنا أدمجهم في فيديو")


@dp.message(Command("help"))
async def help_(m: Message):
    await m.answer("ابعت أي رابط فيديو وأنا أحمله. لو الفيديو أكبر من 50 ميجا بقلل الجودة تلقائياً.\n"
                   f"الحد: {RATE_COUNT} فيديوهات كل {RATE_WINDOW // 60} دقائق.")



# ---------- سلايد شو تيك توك (صور + أغنية) ----------
TIKTOK = re.compile(r"(tiktok\.com)", re.I)
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"}


async def resolve_url(url):
    """يفك اللينكات القصيرة (vm.tiktok.com) عشان نعرف لو سلايد شو."""
    try:
        async with aiohttp.ClientSession(headers=UA, timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.get(url, allow_redirects=True) as r:
                return str(r.url)
    except Exception:
        return url


class NoImages(Exception):
    pass


ALT_URLS = {}   # رابط صورة -> روابط بديلة من CDN تاني


async def fetch_slideshow_page(url):
    """يقرأ بيانات السلايد شو مباشرة من صفحة تيك توك (من غير خدمة خارجية)."""
    import json
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
         "Accept-Language": "en-US,en;q=0.9"}
    async with aiohttp.ClientSession(headers=h, timeout=aiohttp.ClientTimeout(total=30)) as s:
        async with s.get(url, allow_redirects=True) as r:
            html = await r.text()
    mt = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S)
    if not mt:
        raise RuntimeError("no page data")
    scope = json.loads(mt.group(1)).get("__DEFAULT_SCOPE__", {})
    it = ((scope.get("webapp.video-detail") or {}).get("itemInfo") or {}).get("itemStruct") or {}
    if not it:
        raise RuntimeError("no item data")
    imgs = []
    for i in (it.get("imagePost") or {}).get("images", []):
        ul = i["imageURL"]["urlList"]
        imgs.append(ul[0])
        ALT_URLS[ul[0]] = ul[1:]
    if not imgs:
        raise NoImages()
    return it.get("desc") or "", imgs, (it.get("music") or {}).get("playUrl")


async def fetch_slideshow(url):
    try:
        return await fetch_slideshow_page(url)
    except NoImages:
        raise RuntimeError("no images")
    except Exception as e:
        log.info("page scrape failed (%s), trying tikwm", str(e)[:100])
    return await fetch_slideshow_tikwm(url)


async def fetch_slideshow_tikwm(url):
    """يرجع (عنوان، [روابط الصور]، رابط الصوت) من خدمة tikwm. خدمة خارجية، ممكن تقف."""
    api = "https://www.tikwm.com/api/"
    async with aiohttp.ClientSession(headers=UA, timeout=aiohttp.ClientTimeout(total=30)) as s:
        async with s.get(api, params={"url": url, "hd": 1}) as r:
            data = ((await r.json(content_type=None)) or {}).get("data") or {}
    imgs = data.get("images") or []
    if not imgs:
        raise RuntimeError("no images")
    music = data.get("music") or (data.get("music_info") or {}).get("play")
    return (data.get("title") or ""), imgs, music


async def fetch_file(session, url, path):
    last = None
    from yarl import URL
    cands = [url] + list(ALT_URLS.get(url, []))
    for attempt in range(max(3, len(cands) + 1)):
        cur = cands[attempt % len(cands)]
        try:
            async with session.get(URL(cur, encoded=True)) as r:
                r.raise_for_status()
                with open(path, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 16):
                        f.write(chunk)
            return
        except Exception as e:
            last = e
            log.info("fetch_file attempt %d failed: %s", attempt + 1, str(e)[:100])
            await asyncio.sleep(1.5)
    raise last


async def audio_duration(path):
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await p.communicate()
    try:
        return float(out.decode().strip())
    except ValueError:
        return 0.0


async def process_slideshow(m: Message, url: str, merge_video: bool, data=None, offer_key=None):
    status = await m.answer("جاري التحميل... ⏳")
    tmp = tempfile.mkdtemp(prefix="sl_")
    try:
        title, imgs, music = data or await fetch_slideshow(url)
        imgs = imgs[:35]
        paths = []
        async with aiohttp.ClientSession(headers={**UA, "Referer": "https://www.tiktok.com/"},
                                         timeout=aiohttp.ClientTimeout(total=120)) as s:
            for i, u in enumerate(imgs):
                p = os.path.join(tmp, f"{i:02d}.jpg")
                await fetch_file(s, u, p)
                paths.append(p)
            audio = None
            if music:
                raw = os.path.join(tmp, "song_raw")
                audio = os.path.join(tmp, "song.mp3")
                try:
                    await fetch_file(s, music, raw)
                    try:
                        await run_ffmpeg("-i", raw, "-vn", "-c:a", "libmp3lame", "-b:a", "192k", audio)
                    except Exception:
                        shutil.copy(raw, audio)
                except Exception:
                    audio = None
        await status.edit_text("جاري الرفع... 📤" if not merge_video else "جاري الدمج... 🎞")
        if merge_video:
            dur = await audio_duration(audio) if audio else 0
            per = min(15.0, max(2.5, (dur / len(paths)) if dur else 3.0))
            lst = os.path.join(tmp, "list.txt")
            with open(lst, "w") as f:
                for p in paths:
                    f.write(f"file '{p}'\nduration {per}\n")
                f.write(f"file '{paths[-1]}'\n")
            out = os.path.join(tmp, "out.mp4")
            args = ["-f", "concat", "-safe", "0", "-i", lst]
            if audio:
                args += ["-i", audio]
            args += ["-vf", "scale=720:1280:force_original_aspect_ratio=decrease,"
                            "pad=720:1280:(ow-iw)/2:(oh-ih)/2:black,format=yuv420p,fps=25",
                     "-c:v", "libx264", "-preset", "veryfast"]
            if audio:
                args += ["-c:a", "aac", "-b:a", "192k"]
                args += ["-shortest"]
            args += ["-movflags", "+faststart", out]
            await run_ffmpeg(*args)
            if os.path.getsize(out) > MAX_BYTES:
                await status.edit_text("الفيديو الناتج كبير. جرب الملفات المنفصلة 😕")
                return
            await m.answer_video(FSInputFile(out), caption=title[:200] or None,
                                 width=720, height=1280, supports_streaming=True)
        else:
            for i in range(0, len(paths), 10):
                group = [InputMediaPhoto(media=FSInputFile(p), caption=(title[:200] if (i == 0 and j == 0 and title) else None))
                         for j, p in enumerate(paths[i:i + 10])]
                if len(group) == 1:
                    await m.answer_photo(group[0].media, caption=group[0].caption)
                else:
                    await m.answer_media_group(group)
            kb = None
            if offer_key:
                kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="حوّلهم لفيديو 🎬", callback_data=f"m:{offer_key}")]])
            if audio and os.path.getsize(audio) <= MAX_BYTES:
                await m.answer_audio(FSInputFile(audio), title=(title or "TikTok")[:60], reply_markup=kb)
            elif kb:
                await m.answer("تحب أحوّلهم لفيديو؟", reply_markup=kb)
        await status.delete()
    except Exception as e:
        log.warning("slideshow failed %s: %s", url, e)
        await status.edit_text("معرفتش أحمل السلايد شو ده. ممكن يكون خاص أو الخدمة واقفة مؤقتاً. جرب تاني بعد شوية.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


pending_links = {}            # id -> (user_id, url, time)
pending_media = {}            # user_id -> {"photo": (file_id, t), "audio": (file_id, t, dur)}
MEDIA_TTL = 600


def cleanup_pending():
    now = time.time()
    for k in [k for k, v in pending_links.items() if now - v[2] > 3600]:
        pending_links.pop(k, None)
    for u in [u for u, v in pending_media.items()
              if all(now - x[1] > MEDIA_TTL for x in v.values())]:
        pending_media.pop(u, None)


@dp.message(F.text)
async def handle(m: Message):
    if ALLOWED and m.from_user.id not in ALLOWED:
        return
    urls = [u.rstrip(".,)") for u in URL_RE.findall(m.text)]
    dropped = [u for u in urls if DROPPED.search(u)]
    urls = [u for u in urls if SUPPORTED.search(u)]
    if not urls:
        if dropped:
            await m.reply(ONLY_MSG)
        elif URL_RE.search(m.text):
            await m.reply("الرابط ده مش مدعوم. ابعت رابط من تيك توك أو فيسبوك.")
        elif m.chat.type == "private":
            await m.reply("ابعتلي رابط فيديو 🔗\nأو ابعت صورة + ملف صوت وأنا أدمجهم في فيديو 🎞")
        return
    cleanup_pending()
    for url in urls[:3]:
        if TIKTOK.search(url):
            url = await resolve_url(url)
        key = f"{m.message_id}{abs(hash(url)) % 10000}"
        pending_links[key] = (m.from_user.id, url, time.time())
        slide = None
        if TIKTOK.search(url):
            try:
                slide = await fetch_slideshow(url)
            except Exception:
                slide = None
            if slide is None and "/photo/" in url:
                await m.reply("معرفتش أجيب السلايد شو ده دلوقتي. جرب تاني بعد شوية.")
                continue
        if slide:
            uid = m.from_user.id
            if uid in busy:
                await m.reply("استنى لما الحالي يخلص ⏳")
                continue
            ok, wait = rate_ok(uid)
            if not ok:
                await m.reply(f"كتر الطلبات. جرب بعد {wait} دقيقة ⏳")
                continue
            busy.add(uid)
            try:
                await process_slideshow(m, url, merge_video=False, data=slide, offer_key=key)
            finally:
                busy.discard(uid)
            continue
        row = [InlineKeyboardButton(text="🎬 فيديو بأعلى جودة", callback_data=f"v:{key}"),
               InlineKeyboardButton(text="🎵 صوت فقط (MP3)", callback_data=f"a:{key}")]
        text = "عايز تنزّل إيه؟"
        await m.reply(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[row]))


@dp.callback_query(F.data.regexp(r"^[vasm]:"))
async def choose(cb: CallbackQuery):
    mode, key = cb.data.split(":", 1)
    item = pending_links.get(key)
    if not item or item[0] != cb.from_user.id:
        await cb.answer("الطلب ده انتهى، ابعت الرابط تاني", show_alert=True)
        return
    uid = cb.from_user.id
    if uid in busy:
        await cb.answer("استنى لما الحالي يخلص ⏳", show_alert=True)
        return
    ok, wait = rate_ok(uid)
    if not ok:
        await cb.answer(f"كتر الطلبات. جرب بعد {wait} دقيقة ⏳", show_alert=True)
        return
    pending_links.pop(key, None)
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    busy.add(uid)
    try:
        if mode in ("s", "m"):
            await process_slideshow(cb.message, item[1], merge_video=(mode == "m"))
        else:
            await process(cb.message, item[1], audio=(mode == "a"))
    finally:
        busy.discard(uid)


# ---------- صورة + صوت = فيديو ----------
@dp.message(F.photo | F.audio | F.voice | F.document)
async def media(m: Message):
    if ALLOWED and m.from_user.id not in ALLOWED:
        return
    uid = m.from_user.id
    slot = pending_media.setdefault(uid, {})
    now = time.time()
    if m.photo:
        slot["photo"] = (m.photo[-1].file_id, now)
    elif m.audio:
        slot["audio"] = (m.audio.file_id, now, m.audio.duration or 0)
    elif m.voice:
        slot["audio"] = (m.voice.file_id, now, m.voice.duration or 0)
    elif m.document and (m.document.mime_type or "").startswith("image/"):
        slot["photo"] = (m.document.file_id, now)
    elif m.document and (m.document.mime_type or "").startswith("audio/"):
        slot["audio"] = (m.document.file_id, now, 0)
    else:
        return
    for k in list(slot):
        if now - slot[k][1] > MEDIA_TTL:
            slot.pop(k)
    if "photo" in slot and "audio" not in slot:
        await m.reply("تمام استلمت الصورة 🖼 ابعت ملف الصوت دلوقتي.")
    elif "audio" in slot and "photo" not in slot:
        await m.reply("تمام استلمت الصوت 🎧 ابعت الصورة دلوقتي.")
    else:
        photo, audio = slot.pop("photo"), slot.pop("audio")
        if uid in busy:
            slot["photo"], slot["audio"] = photo, audio
            await m.reply("استنى لما الحالي يخلص ⏳")
            return
        ok, wait = rate_ok(uid)
        if not ok:
            slot["photo"], slot["audio"] = photo, audio
            await m.reply(f"كتر الطلبات. جرب تاني بعد {wait} دقيقة ⏳")
            return
        busy.add(uid)
        try:
            await merge(m, photo[0], audio[0], audio[2])
        finally:
            busy.discard(uid)


async def merge(m: Message, photo_id, audio_id, dur):
    status = await m.reply("جاري الدمج... ⏳")
    tmp = tempfile.mkdtemp(prefix="mrg_")
    try:
        img, aud, out = (os.path.join(tmp, n) for n in ("img", "aud", "out.mp4"))
        await m.bot.download(photo_id, destination=img)
        await m.bot.download(audio_id, destination=aud)
        total = await audio_duration(aud)
        if total <= 0 or total > 1800:
            await status.edit_text("معرفتش أقرأ ملف الصوت أو هو أطول من 30 دقيقة.")
            return
        await run_ffmpeg("-loop", "1", "-framerate", "2", "-i", img, "-i", aud,
                         "-t", f"{total:.2f}",
                         "-c:v", "libx264", "-tune", "stillimage", "-preset", "veryfast",
                         "-pix_fmt", "yuv420p",
                         "-vf", "scale=trunc(min(iw\\,1280)/2)*2:-2",
                         "-c:a", "aac", "-b:a", "192k", "-shortest",
                         "-movflags", "+faststart", out)
        if os.path.getsize(out) > MAX_BYTES:
            await status.edit_text("الفيديو الناتج أكبر من 50 ميجا. جرب ملف صوت أقصر 😕")
            return
        await m.reply_video(FSInputFile(out), supports_streaming=True)
        await status.delete()
    except Exception as e:
        log.warning("merge failed: %s", e)
        msg = "ملف كبير. تليجرام بيسمح للبوت يستقبل ملفات لحد 20 ميجا بس." if "too big" in str(e).lower() \
            else "معرفتش أدمج الملفين. اتأكد إنهم صورة وملف صوت عاديين وجرب تاني."
        await status.edit_text(msg)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def process(m: Message, url: str, audio: bool = False):
    status = await m.answer("جاري التحميل... ⏳")
    tmp = tempfile.mkdtemp(prefix="vid_")
    try:
        async with sem:
            if audio:
                path, info = await asyncio.to_thread(download_audio_sync, url, tmp)
                height = None
            else:
                try:
                    path, info, height = await asyncio.to_thread(download_sync, url, tmp)
                except LongVideo:
                    await status.edit_text("الفيديو طويل، هحمله وأقسمه أجزاء بجودة 480p. ممكن ياخد وقت ⏳")
                    await stream_parts(m, url, tmp)
                    await status.delete()
                    return
        parts = None
        if not audio and os.path.getsize(path) > MAX_BYTES:
            await status.edit_text("الفيديو طويل، هقسمه أجزاء ✂️")
            parts = await split_video(path, tmp)
        elif not audio:
            path = await make_compatible(path, tmp)
        await status.edit_text("جاري الرفع... 📤")
        cap = (info.get("title") or "")[:200]
        if height:
            cap += f"\n(اتقللت الجودة لـ {height}p عشان حد تليجرام)"
        if parts:
            for i, part in enumerate(parts, 1):
                await m.answer_video(FSInputFile(part), caption=f"{cap}\nالجزء {i} من {len(parts)}"[:1000],
                                     supports_streaming=True)
        elif audio:
            await m.answer_audio(FSInputFile(path), title=(info.get("title") or "")[:60] or None,
                                 performer=(info.get("uploader") or "")[:60] or None,
                                 duration=int(info.get("duration") or 0) or None)
        else:
            try:
                await m.answer_video(FSInputFile(path), caption=cap or None,
                                     duration=int(info.get("duration") or 0) or None,
                                     width=info.get("width"), height=info.get("height"),
                                     supports_streaming=True)
            except Exception:
                log.exception("send_video failed, trying document")
                await m.answer_document(FSInputFile(path), caption=cap or None)
        await status.delete()
    except Exception as e:
        log.warning("failed %s: %s", url, e)
        await status.edit_text(explain(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def selftest():
    """بعد كل تشغيل: يجرب يوصل لمواقع من سيرفر Railway ويكتب النتيجة في اللوج (مفيش رسايل لحد)."""
    await asyncio.sleep(5)
    tests = ["https://www.facebook.com/facebook/videos/10153231379946729/"]
    for u in tests:
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 30}
        if COOKIES:
            opts["cookiefile"] = COOKIES
        try:
            def run(u=u, opts=opts):
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(u, download=False)
            info = await asyncio.to_thread(run)
            log.info("SELFTEST ok %s formats=%d", u, len(info.get("formats") or []))
        except Exception as e:
            log.info("SELFTEST FAIL %s: %s", u, str(e)[:160])
    try:
        d = await fetch_slideshow("https://www.tiktok.com/@/video/7714672583509150983")
        async with aiohttp.ClientSession(headers={**UA, "Referer": "https://www.tiktok.com/"}) as s:
            await fetch_file(s, d[1][0], "/tmp/selftest.jpg")
        log.info("SELFTEST ok tiktok slideshow (%d images)", len(d[1]))
    except Exception as e:
        log.info("SELFTEST FAIL tiktok slideshow: %s", str(e)[:160])


async def main():
    bot = Bot(TOKEN, session=AiohttpSession(timeout=600))
    await bot.delete_webhook(drop_pending_updates=True)
    try:
        bad = re.compile(r"instagram|youtube|insta|انستجرام|إنستجرام|انستغرام|يوتيوب", re.I)
        cur = [(await bot.get_my_name()).name,
               (await bot.get_my_description()).description,
               (await bot.get_my_short_description()).short_description]
        log.info("PROFILE before: %r", cur)
        if bad.search(cur[0] or ""):
            await bot.set_my_name(name="نزّلها | فيسبوك وتيك توك")
        if bad.search(cur[1] or "") or not cur[1]:
            await bot.set_my_description(description="ابعتلي رابط فيديو من فيسبوك أو تيك توك وأنا أحمله لك بأعلى جودة، فيديو أو MP3 ✨ وسلايد شو تيك توك كمان 🎞")
        if bad.search(cur[2] or "") or not cur[2]:
            await bot.set_my_short_description(short_description="تحميل فيديوهات فيسبوك وتيك توك بأعلى جودة 🎬")
        cur = [(await bot.get_my_name()).name,
               (await bot.get_my_description()).description,
               (await bot.get_my_short_description()).short_description]
        log.info("PROFILE after: %r", cur)
    except Exception as e:
        log.info("PROFILE update failed: %s", e)
    if os.getenv("SELFTEST", "1") != "0":
        asyncio.create_task(selftest())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
