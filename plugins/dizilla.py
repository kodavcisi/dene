import asyncio
import json
import os
import re
import shutil
import time
from urllib.parse import urlparse, parse_qs

from pyrogram.enums import ChatAction
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from config import DOWNLOAD_LOCATION, TG_MAX_FILE_SIZE
from functions.ffmpeg import VideoThumb, VideoMetaData, DocumentThumb
from functions.progress import progress_for_pyrogram

import logging
LOGGER = logging.getLogger(__name__)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"

_TR_MAP = {
    "bolum": "Bölüm",
    "sezon": "Sezon",
}

MAX_FILENAME_LENGTH = 80


# -------------------------
# Helpers
# -------------------------
def _short(s: str, n: int = 180) -> str:
    s = s or ""
    return s if len(s) <= n else (s[:n] + "...(truncated)")


def _redact_cmd_for_logs(cmd: list[str]) -> str:
    """
    Cookie gibi hassas header'ları logdan saklar.
    (Burada --add-header'dan sonra gelen tek argümanı maskeliyoruz.)
    """
    out = []
    redact_next = False
    for item in cmd:
        if redact_next:
            out.append("<redacted>")
            redact_next = False
            continue
        low = item.lower() if isinstance(item, str) else ""
        if low == "--add-header":
            out.append(item)
            redact_next = True
        else:
            out.append(item)
    return " ".join(out)


def _escape_html(s: str) -> str:
    if s is None:
        return ""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slug_to_title(slug: str) -> str:
    """Convert a dizilla.to URL slug to a human-readable Turkish title."""
    words = slug.split("-")
    result = []
    for word in words:
        lower = word.lower()
        if lower in _TR_MAP:
            if result and result[-1].rstrip(".").isdigit():
                result[-1] = result[-1].rstrip(".") + "."
            result.append(_TR_MAP[lower])
        else:
            result.append(word.capitalize())
    return " ".join(result)


# -------------------------
# Playwright capture
# -------------------------
async def click_play_everywhere(page) -> None:
    """Try clicking common play controls to trigger m3u8 requests."""
    selectors = [
        "button:has-text('Play')",
        "button:has-text('PLAY')",
        ".vjs-big-play-button",
        ".jw-icon-playback",
        ".play",
        "video",
        "iframe",
        "#player",
    ]

    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                await loc.click(timeout=800, force=True)
                await page.wait_for_timeout(200)
        except Exception:
            pass

    try:
        vs = page.viewport_size
        if vs:
            await page.mouse.click(vs["width"] // 2, vs["height"] // 2)
            await page.wait_for_timeout(200)
    except Exception:
        pass

    try:
        for fr in page.frames:
            if fr == page.main_frame:
                continue
            try:
                await fr.click(".vjs-big-play-button", timeout=400, force=True)
            except Exception:
                pass
    except Exception:
        pass


async def capture_m3u8_playwright(dizilla_url: str) -> dict:
    """
    Open dizilla page, capture master/index m3u8 URL + headers.
    """
    from playwright.async_api import async_playwright

    captured = {
        "m3u8_url": None,
        "referer": "",
        "cookie": "",
        "origin": "",
        "user_agent": UA,
        "iframe_v": None,
    }

    def _is_preferred(url: str) -> bool:
        u = url.lower()
        return ("master" in u) or ("index" in u)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            context = await browser.new_context(
                user_agent=UA,
                viewport={"width": 1280, "height": 720},
            )

            async def route_handler(route, request):
                req_url = request.url

                # capture iframe v (referer fallback)
                if "iframe.php?v=" in req_url and captured["iframe_v"] is None:
                    try:
                        parsed = urlparse(req_url)
                        params = parse_qs(parsed.query)
                        v = params.get("v", [None])[0]
                        if v:
                            captured["iframe_v"] = v
                    except Exception:
                        pass

                # capture m3u8/mp4
                if (".m3u8" in req_url) or (".mp4" in req_url):
                    if (not captured["m3u8_url"]) or _is_preferred(req_url):
                        captured["m3u8_url"] = req_url
                        try:
                            headers = await request.all_headers()
                        except Exception:
                            headers = request.headers or {}

                        captured["referer"] = headers.get("referer", "") or ""
                        captured["cookie"] = headers.get("cookie", "") or ""
                        captured["origin"] = headers.get("origin", "") or ""
                        captured["user_agent"] = headers.get("user-agent", UA) or UA

                        await route.abort()
                        return

                await route.continue_()

            await context.route("**/*", route_handler)

            page = await context.new_page()
            try:
                await page.goto(dizilla_url, wait_until="domcontentloaded", timeout=90000)
            except Exception:
                pass

            for _ in range(40):
                if captured["m3u8_url"]:
                    break
                await click_play_everywhere(page)
                await page.wait_for_timeout(1000)

            try:
                await context.unroute("**/*", route_handler)
            except Exception:
                pass

            await context.close()
        finally:
            await browser.close()

    return captured


def get_referer(captured: dict) -> str:
    """Referer priority: real header > iframe fallback > empty."""
    referer = captured.get("referer", "") or ""
    if referer:
        return referer
    iframe_v = captured.get("iframe_v")
    if iframe_v:
        return f"https://four.pichive.online/iframe.php?v={iframe_v}"
    return ""


# -------------------------
# Master.m3u8 parse
# -------------------------
MEDIA_RE = re.compile(
    r'#EXT-X-MEDIA:.*?TYPE=AUDIO.*?NAME="(?P<name>[^"]+)".*?URI="(?P<uri>[^"]+)"',
    re.IGNORECASE,
)
STREAM_RE = re.compile(
    r"#EXT-X-STREAM-INF:.*?RESOLUTION=(?P<w>\d+)x(?P<h>\d+).*?NAME=(?P<name>[^,\s]+)",
    re.IGNORECASE,
)


def _label_video(h: int) -> str:
    return f"🎬 {h}p" if h else "🎬 Video"


def parse_master_m3u8(master_text: str) -> tuple[dict, dict]:
    """
    Returns:
      audio_map: { "<NAME>": "<URI>" }  (URI is usually ld.php?... m3u8)
      video_map: { <height:int>: "<variant_url>" } (variant is usually l.php?... m3u8)
    """
    audio_map: dict[str, str] = {}
    video_map: dict[int, str] = {}

    lines = [ln.strip() for ln in (master_text or "").splitlines() if ln.strip()]
    i = 0
    while i < len(lines):
        ln = lines[i]

        m = MEDIA_RE.search(ln)
        if m:
            name = m.group("name").strip()
            uri = m.group("uri").strip()
            audio_map[name] = uri
            i += 1
            continue

        s = STREAM_RE.search(ln)
        if s:
            h = int(s.group("h") or "0")
            if i + 1 < len(lines):
                vurl = lines[i + 1].strip()
                if vurl and not vurl.startswith("#"):
                    video_map.setdefault(h, vurl)
            i += 2
            continue

        i += 1

    return audio_map, video_map


async def fetch_text_with_headers(url: str, referer: str, cookie: str, origin: str, user_agent: str) -> str:
    """
    Fetch master.m3u8 text with captured headers using curl.
    """
    cmd = [
        "curl",
        "-L",
        "-sS",
        "--compressed",
        "-H",
        f"Referer: {referer}",
        "-H",
        f"User-Agent: {user_agent or UA}",
    ]
    if origin:
        cmd += ["-H", f"Origin: {origin}"]
    if cookie:
        cmd += ["-H", f"Cookie: {cookie}"]
    cmd += [url]

    LOGGER.info("[DIZILLA][DEBUG] curl cmd=%s", _redact_cmd_for_logs(cmd))
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"curl failed ({proc.returncode}): {_short(err.decode('utf-8','replace'), 500)}")
    return out.decode("utf-8", "replace")


# -------------------------
# Callbacks / UI
# -------------------------
async def dizilla_trigger(bot, update, url: str, file_name: str = None):
    """
    1) Playwright ile master.m3u8 yakala
    2) master.m3u8 içeriğini indir (curl)
    3) audio/video URI'larını parse et
    4) Video kalite butonları göster (720p/1080p vs)
    """
    message_id = update.id
    user_id = update.from_user.id
    session_id = str(time.time())

    send_message = await update.reply(
        text="🎬 Dizilla linki tespit edildi. Sayfa taranıyor...",
        disable_web_page_preview=True,
        reply_to_message_id=message_id,
    )

    if file_name:
        title = file_name.strip()
    else:
        try:
            path_parts = urlparse(url).path.strip("/").split("/")
            slug = path_parts[-1] if path_parts else ""
            slug = re.sub(r"-\d+$", "", slug)
            title = slug_to_title(slug) if slug else "Dizilla Video"
        except Exception:
            title = "Dizilla Video"

    await send_message.edit_text("🎬 Playwright ile m3u8 yakalanıyor... ⏳")

    try:
        captured = await capture_m3u8_playwright(url)
    except Exception as e:
        LOGGER.error(f"Playwright error: {e}")
        await send_message.edit_text(f"❌ Playwright hatası: {e}")
        return

    if not captured.get("m3u8_url"):
        await send_message.edit_text("❌ m3u8 URL yakalanamadı. Sayfa oynatıcıyı başlatamadı.")
        return

    referer = get_referer(captured)
    if not referer:
        await send_message.edit_text("❌ Referer tespit edilemedi.")
        return

    cookie = captured.get("cookie", "")
    origin = captured.get("origin", "")
    user_agent = captured.get("user_agent", UA) or UA
    master_url = captured["m3u8_url"]

    await send_message.edit_text("🔍 Master.m3u8 indiriliyor...")

    try:
        master_text = await fetch_text_with_headers(master_url, referer, cookie, origin, user_agent)
    except Exception as e:
        await send_message.edit_text(f"❌ master.m3u8 indirilemedi: {e}")
        return

    audio_map, video_map = parse_master_m3u8(master_text)

    LOGGER.info("[DIZILLA][DEBUG] audio tracks=%s", list(audio_map.keys()))
    LOGGER.info("[DIZILLA][DEBUG] video variants=%s", sorted(video_map.keys(), reverse=True))

    if not video_map:
        await send_message.edit_text("❌ Master içinde video varyantı bulunamadı.")
        return

    preferred = [h for h in (1080, 720) if h in video_map]
    heights = preferred if preferred else sorted(video_map.keys(), reverse=True)

    # Persist session (audio_map + video_map)
    session_data = {
        "title": title,
        "file_name": file_name,
        "referer": referer,
        "cookie": cookie,
        "origin": origin,
        "user_agent": user_agent,
        "audio_map": audio_map,  # name -> ld.php m3u8
        "video_map": {str(k): v for k, v in video_map.items()},  # height(str) -> l.php m3u8
    }
    os.makedirs(DOWNLOAD_LOCATION, exist_ok=True)
    session_path = os.path.join(DOWNLOAD_LOCATION, f"{user_id}_dizilla_{session_id}.json")
    with open(session_path, "w", encoding="utf8") as f:
        json.dump(session_data, f, ensure_ascii=False)

    inline_keyboard = []
    for h in heights:
        cb_data = f"dizilla|q|{h}|{session_id}"
        if len(cb_data.encode("utf-8")) <= 64:
            inline_keyboard.append([InlineKeyboardButton(_label_video(int(h)), callback_data=cb_data)])
    inline_keyboard.append([InlineKeyboardButton("♨ İptal et", callback_data="close")])

    # Use HTML-safe title (avoid pyrogram parser warnings)
    await send_message.edit_text(
        text=f"🎬 <b>{_escape_html(title)}</b>\n\nKalite seçin:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard),
        disable_web_page_preview=True,
    )


async def dizilla_callback(bot, cb):
    parts = cb.data.split("|")
    action = parts[1] if len(parts) > 1 else ""
    if action == "q":
        await _handle_quality_selection(bot, cb, parts)
    elif action == "a":
        await _handle_audio_selection(bot, cb, parts)
    else:
        await cb.message.delete(True)


async def _handle_quality_selection(bot, cb, parts):
    """
    1) User selects quality (height)
    2) Show ALL audio tracks from master as buttons: 🔊 NAME
    """
    if len(parts) < 4:
        return
    height = parts[2]
    session_id = parts[3]

    user_id = cb.from_user.id
    message = cb.message
    chat_id = message.chat.id
    msg_id = message.id

    if message.reply_to_message and message.reply_to_message.from_user:
        if message.reply_to_message.from_user.id != user_id:
            await bot.answer_callback_query(callback_query_id=cb.id, text="Bu butonlar sana ait değil.", show_alert=True)
            return

    session_path = os.path.join(DOWNLOAD_LOCATION, f"{user_id}_dizilla_{session_id}.json")
    try:
        with open(session_path, "r", encoding="utf8") as f:
            session = json.load(f)
    except FileNotFoundError:
        await bot.edit_message_text("❌ Oturum verisi bulunamadı.", chat_id=chat_id, message_id=msg_id)
        return

    title = session.get("title", "Dizilla Video")
    audio_map = session.get("audio_map", {}) or {}

    # If there are no separate audio tracks, download video only
    if not audio_map:
        await _start_download(bot, cb, session, session_id, height, None)
        return

    # Show ALL audio tracks found in master (no Türkçe/İspanyolca filter)
    inline_keyboard = []
    # stable order: default first is not requested, so just sort by name
    for audio_name in sorted(audio_map.keys(), key=lambda s: s.lower()):
        label = f"🔊 {audio_name}"
        cb_data = f"dizilla|a|{audio_name}|{height}|{session_id}"
        # callback_data 64 byte limit; if too long, we truncate name in callback key
        if len(cb_data.encode("utf-8")) <= 64:
            inline_keyboard.append([InlineKeyboardButton(label, callback_data=cb_data)])

    # If no buttons due to callback limit, fallback to video-only
    if not inline_keyboard:
        await _start_download(bot, cb, session, session_id, height, None)
        return

    inline_keyboard.append([InlineKeyboardButton("♨ İptal et", callback_data="close")])

    await bot.edit_message_text(
        text=f"🎬 <b>{_escape_html(title)}</b>\n\nSes dili seçin:",
        chat_id=chat_id,
        message_id=msg_id,
        reply_markup=InlineKeyboardMarkup(inline_keyboard),
    )


async def _handle_audio_selection(bot, cb, parts):
    """
    User selected audio track name (NAME from master) + height.
    """
    if len(parts) < 5:
        return
    audio_name = parts[2]
    height = parts[3]
    session_id = parts[4]

    user_id = cb.from_user.id
    message = cb.message
    chat_id = message.chat.id
    msg_id = message.id

    if message.reply_to_message and message.reply_to_message.from_user:
        if message.reply_to_message.from_user.id != user_id:
            await bot.answer_callback_query(callback_query_id=cb.id, text="Bu butonlar sana ait değil.", show_alert=True)
            return

    session_path = os.path.join(DOWNLOAD_LOCATION, f"{user_id}_dizilla_{session_id}.json")
    try:
        with open(session_path, "r", encoding="utf8") as f:
            session = json.load(f)
    except FileNotFoundError:
        await bot.edit_message_text("❌ Oturum verisi bulunamadı.", chat_id=chat_id, message_id=msg_id)
        return

    await _start_download(bot, cb, session, session_id, height, audio_name)


# -------------------------
# Download: video + audio separately, then mux
# Fix: audio -f error => DO NOT pass master format IDs to ld.php.
# Use no -f for audio URL (or -f best), and remove -N.
# -------------------------
async def _probe_has_audio(path: str) -> bool:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
        path,
    ]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, _ = await proc.communicate()
    return bool(out.decode("utf-8", "replace").strip())


async def _start_download(bot, cb, session, session_id, height: str, audio_name: str | None):
    user_id = cb.from_user.id
    message = cb.message
    chat_id = message.chat.id
    msg_id = message.id

    title = session.get("title", "Dizilla Video")
    file_name = session.get("file_name") or title
    safe_name = re.sub(r'[\\/*?:"<>|]', "", file_name)[:MAX_FILENAME_LENGTH]

    referer = session["referer"]
    cookie = session.get("cookie", "")
    origin = session.get("origin", "")
    user_agent = session.get("user_agent", UA) or UA

    audio_map = session.get("audio_map", {}) or {}
    video_map = session.get("video_map", {}) or {}

    video_url = video_map.get(str(height))
    audio_url = audio_map.get(audio_name) if audio_name else None

    if not video_url:
        await bot.edit_message_text("❌ Seçilen kalite için video URL bulunamadı.", chat_id=chat_id, message_id=msg_id)
        return

    if audio_name and (not audio_url):
        await bot.edit_message_text("❌ Seçilen ses bulunamadı (master içinde yok).", chat_id=chat_id, message_id=msg_id)
        return

    dtime = str(time.time())
    tmp_dir = os.path.join(DOWNLOAD_LOCATION, str(user_id), dtime)
    os.makedirs(tmp_dir, exist_ok=True)

    session_path = os.path.join(DOWNLOAD_LOCATION, f"{user_id}_dizilla_{session_id}.json")

    video_out = os.path.join(tmp_dir, f"{safe_name}_video.mp4")
    audio_out = os.path.join(tmp_dir, f"{safe_name}_audio.m4a")
    mux_out = os.path.join(tmp_dir, f"{safe_name}.mp4")

    # IMPORTANT: -N removed
    base_cmd = [
        "yt-dlp",
        "--no-warnings",
        "--no-check-certificate",
        "--impersonate",
        "chrome",
        "--referer",
        referer,
    ]
    if cookie:
        base_cmd += ["--add-header", f"Cookie:{cookie}"]
    if origin:
        base_cmd += ["--add-header", f"Origin:{origin}"]
    if user_agent:
        base_cmd += ["--add-header", f"User-Agent:{user_agent}"]

    # 1) Download video variant playlist
    await bot.edit_message_text(text=f"📥 <b>{_escape_html(title)}</b> video indiriliyor...", chat_id=chat_id, message_id=msg_id)
    cmd_video = base_cmd + ["-f", "best", video_url, "-o", video_out]
    LOGGER.info("[DIZILLA][DEBUG] yt-dlp video cmd=%s", _redact_cmd_for_logs(cmd_video))

    pvid = await asyncio.create_subprocess_exec(*cmd_video, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, err_v = await pvid.communicate()
    if pvid.returncode != 0 or not os.path.exists(video_out):
        await bot.edit_message_text(
            text=f"❌ Video indirilemedi:\n{_escape_html(_short(err_v.decode('utf-8','replace'), 800))}",
            chat_id=chat_id,
            message_id=msg_id,
        )
        return

    # 2) Download audio playlist (ld.php...) - IMPORTANT FIX:
    #    Do NOT use master -F IDs here, and avoid bestaudio selector.
    if audio_url:
        await bot.edit_message_text(text=f"📥 <b>{_escape_html(title)}</b> ses indiriliyor...", chat_id=chat_id, message_id=msg_id)

        # safest: no -f, let yt-dlp pick the only available stream
        cmd_audio = base_cmd + [audio_url, "-o", audio_out]
        LOGGER.info("[DIZILLA][DEBUG] yt-dlp audio cmd=%s", _redact_cmd_for_logs(cmd_audio))

        paud = await asyncio.create_subprocess_exec(*cmd_audio, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _, err_a = await paud.communicate()
        if paud.returncode != 0 or not os.path.exists(audio_out):
            await bot.edit_message_text(
                text=f"❌ Ses indirilemedi:\n{_escape_html(_short(err_a.decode('utf-8','replace'), 800))}",
                chat_id=chat_id,
                message_id=msg_id,
            )
            return

        # sanity: audio stream exists
        try:
            has_a = await _probe_has_audio(audio_out)
            LOGGER.info("[DIZILLA][DEBUG] audio_out has_audio=%s size=%s path=%s", has_a, os.path.getsize(audio_out), audio_out)
            if not has_a:
                await bot.edit_message_text(
                    text="❌ İndirilen ses dosyasında audio stream bulunamadı.",
                    chat_id=chat_id,
                    message_id=msg_id,
                )
                return
        except Exception as e:
            LOGGER.info("[DIZILLA][DEBUG] ffprobe audio check failed: %s", e)

        # 3) Mux (video + audio)
        await bot.edit_message_text(text=f"🔧 <b>{_escape_html(title)}</b> birleştiriliyor...", chat_id=chat_id, message_id=msg_id)

        cmd_ff = [
            "ffmpeg",
            "-y",
            "-i",
            video_out,
            "-i",
            audio_out,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-b:a",
            "192k",
            "-shortest",
            mux_out,
        ]
        LOGGER.info("[DIZILLA][DEBUG] ffmpeg mux cmd=%s", " ".join(cmd_ff))

        pf = await asyncio.create_subprocess_exec(*cmd_ff, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _, ff_err = await pf.communicate()

        try:
            LOGGER.info("[DIZILLA][DEBUG] ffmpeg mux returncode=%s", pf.returncode)
            LOGGER.info("[DIZILLA][DEBUG] ffmpeg mux stderr(last 30)=%s", ff_err.decode("utf-8", "replace").splitlines()[-30:])
            if os.path.exists(mux_out):
                LOGGER.info("[DIZILLA][DEBUG] mux_out size=%s path=%s", os.path.getsize(mux_out), mux_out)
        except Exception:
            pass

        if pf.returncode != 0 or not os.path.exists(mux_out):
            await bot.edit_message_text(
                text=f"❌ Birleştirme (ffmpeg) başarısız:\n{_escape_html(_short(ff_err.decode('utf-8','replace'), 900))}",
                chat_id=chat_id,
                message_id=msg_id,
            )
            return

        upload_path = mux_out
    else:
        # audio not selected: upload video-only
        upload_path = video_out

    # Upload
    await bot.edit_message_text(text=f"📤 <b>{_escape_html(title)}</b> yükleniyor...", chat_id=chat_id, message_id=msg_id)

    width, height_v, duration = await VideoMetaData(upload_path)
    thumb_path = await VideoThumb(bot, cb, duration, upload_path, session_id)

    start_upload = time.time()
    if message.reply_to_message:
        await message.reply_to_message.reply_chat_action(ChatAction.UPLOAD_VIDEO)

    await bot.send_video(
        chat_id=chat_id,
        video=upload_path,
        caption= _escape_html(re.sub(r"\s+(\d+\.)\s*Sezon\s+", r"\n\1 Sezon ", (title or "").strip())) + "\nTürkçe Altyazı",
        duration=duration,
        width=width,
        height=height_v,
        supports_streaming=True,
        thumb=thumb_path,
        reply_to_message_id=(message.reply_to_message.id if message.reply_to_message else None),
        progress=progress_for_pyrogram,
        progress_args=(f"📤 {title}", message, start_upload),
    )

    try:
        await bot.delete_messages(chat_id=chat_id, message_ids=msg_id, revoke=True)
    except Exception:
        pass

    # Cleanup
    try:
        if os.path.exists(session_path):
            os.remove(session_path)
    except Exception:
        pass
    try:
        if os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass
