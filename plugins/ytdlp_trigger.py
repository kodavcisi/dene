import logging

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(filename)s:%(lineno)d - %(funcName)s() - %(message)s',
    handlers=[
        logging.FileHandler('log.txt', encoding='utf-8'),
        logging.StreamHandler()
    ],
    level=logging.INFO
)

LOGGER = logging.getLogger(__name__)

import os, time, asyncio, json
import re
from PIL import Image
from translation import Translation
from pyrogram import Client, filters
from pyrogram.enums import MessageEntityType, ChatAction
from config import (
    AUTH_CHANNEL, LOG_CHANNEL, DOWNLOAD_LOCATION, CHUNK_SIZE, 
    DEF_THUMB_NAIL_VID_S, HTTP_PROXY, MOLY_LINKLERI
)
from functions. progress import humanbytes
from functions.forcesub import handle_force_subscribe
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from functions.utils import URL_REGEX
from database.database import db
from plugins.pixeldrain_downloader import is_pixeldrain_url, pixeldrain_download


@Client.on_message(filters.regex(pattern=URL_REGEX))
@Client.on_edited_message(filters.regex(pattern=URL_REGEX))
async def echo(bot, update):
    # LOG KANALA URL GÖNDER
    if LOG_CHANNEL:
        try:
            log_message = await update.copy(LOG_CHANNEL)
            log_info = "Gönderen Bilgileri:\n"
            log_info += "\nAd:  " + update.from_user.first_name
            log_info += "\nID: " + str(update.from_user.id)
            log_info += "\nKullanıcı Adı: @" + update.from_user.username if update.from_user.username else ""
            log_info += "\nLink: " + update.from_user.mention
            await log_message.reply_text(
                text=log_info,
                disable_web_page_preview=True,
                quote=True
            )
        except Exception as error:
            LOGGER.error(error)
    
    if not update.from_user: 
        return await update.reply_text("Seni tanımıyorum ahbap.")
    
    if AUTH_CHANNEL: 
        fsub = await handle_force_subscribe(bot, update)
        if fsub == 400:
            return

    # Pixeldrain URL kontrolü ve özel modüle yönlendirme
    message_text = update.text
    if message_text and is_pixeldrain_url(message_text):
        LOGGER.info("Pixeldrain URL tespit edildi, özel modül çağrılıyor")
        await pixeldrain_download(bot, update, message_text)
        return

    message_id = update.id
    chat_id = update. chat.id
    await update.reply_chat_action(ChatAction.TYPING)
    send_message = await update.reply(
        text=f"İşleniyor... ⏳", 
        disable_web_page_preview=True,
        reply_to_message_id=message_id
    )

    LOGGER.info(update.from_user)
    url = update.text

    yt_dlp_username = None
    yt_dlp_password = None
    file_name = None
    random = str(time.time())

    if "|" in url:
        url_parts = url.split("|")
        if len(url_parts) == 2:
            url = url_parts[0]
            file_name = url_parts[1]
        elif len(url_parts) == 4:
            url = url_parts[0]
            file_name = url_parts[1]
            yt_dlp_username = url_parts[2]
            yt_dlp_password = url_parts[3]
        else:
            for entity in update.entities:
                if entity. type == MessageEntityType.TEXT_LINK:
                    url = entity.url
                elif entity.type == MessageEntityType. URL:
                    o = entity.offset
                    l = entity.length
                    url = url[o:o + l]
        if url is not None:
            url = url. strip()
        if file_name is not None:
            file_name = file_name. strip()
        if yt_dlp_username is not None: 
            yt_dlp_username = yt_dlp_username.strip()
        if yt_dlp_password is not None:
            yt_dlp_password = yt_dlp_password.strip()
        LOGGER.info(url)
        LOGGER.info(file_name)
    else:
        for entity in update.entities:
            if entity.type == MessageEntityType.TEXT_LINK:
                url = entity.url
            elif entity.type == MessageEntityType.URL:
                o = entity.offset
                l = entity. length
                url = url[o:o + l]
    
    # ===== VIDMOLY YAKALAYICI KESME NOKTASI =====
    if any(domain in url for domain in ["vidmoly.biz", "vidmoly.net", "vidmoly.me", "vidmoly.to"]):
        await send_message.edit_text("Vidmoly Bot Koruması Geçiliyor ve Link Çözümleniyor... 🕵️‍♂️")
        try:
            from functions.vidmoly_extractor import extract_vidmoly_link
            extracted_link = await extract_vidmoly_link(url)
            if extracted_link:
                url = extracted_link
                await send_message.edit_text("✅ Saf video linki başarıyla yakalandı! İşleniyor...")
            else:
                await send_message.edit_text("❌ Vidmoly linki çıkarılamadı (Cloudflare takılmış olabilir).")
                return False
        except Exception as e:
            LOGGER.error(f"Vidmoly çözümleme hatası: {e}")
            await send_message.edit_text("❌ Vidmoly linki çözümlenirken hata oluştu.")
            return False
    # ============================================

    # YT-DLP KOMUTUNU HAZIRLA
    command_to_exec = [
        "yt-dlp",
        "--no-warnings",
        "--no-check-certificate",
        "--add-header", "Accept: */*",
        "-j",
        url
    ]
    
    if HTTP_PROXY != "":
        command_to_exec.append("--proxy")
        command_to_exec.append(HTTP_PROXY)
    
    # ========== REFERER VE ACCEPT HEADER AYARLARI ==========

    if ".sibnet" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://video.sibnet.ru/")
    
    if ". online" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://vidmoly.to/")
    
    if "storage.diziyou.co" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://storage.diziyou.co/episodes/")
    
    if ".cloud" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://vidmoly.to/")
    
    if ". mubicdn.net" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://mubi.com/")
    
    if ".space" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://vidmoly.to/")
    
    if "gomindex" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://play.dizigom1.com/")
    
    if ". lat" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://vidmoly.to/")
    
    if "https://upstreamcdn.co" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://upstreamcdn.co")
    
    if "closeload" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://closeload.com/")
    
    if "mail.ru" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://my.mail.ru/")
    
    if "hydra" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://diziwatch.net/")
    
    if "tedmosby3" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://www. dzyco.xyz/")
    
    if "rapidrame" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://www.hdfilmcehennemi.fun/") 
    
    if "dramaizle1. xyz" in url:
        command_to_exec.append("--add-header")
        command_to_exec.append("Accept: */*")
    
    if ("hdmomplayer" in url or
        "cehennemstream" in url or
        "betaplayer" in url or
        "cizgipass5" in url):
        command_to_exec. append("--add-header")
        command_to_exec.append("Accept: */*")
    
    if "master" in url:
        command_to_exec.append("--referer")
        command_to_exec.append("https://hdfilmcehennemi.mobi/")
        command_to_exec.append("--referer")
        command_to_exec.append("https://closeload.filmmakinesi.to/")
    
    if ("rectv2024live" in url or
        "load.prectv63.lol" in url):
        command_to_exec.append("--referer")
        command_to_exec.append("https://twitter.com/")
        command_to_exec.append("--user-agent")
        command_to_exec.append("googleusercontent")
    
    # Username/Password
    if yt_dlp_username is not None:
        command_to_exec.append("--username")
        command_to_exec.append(yt_dlp_username)
    if yt_dlp_password is not None:
        command_to_exec.append("--password")
        command_to_exec. append(yt_dlp_password)
    
    # MOLY Linkleri
    if len(MOLY_LINKLERI) != 0:
        for ref in MOLY_LINKLERI:
            if f"{ref}" in url:
                command_to_exec.append("--referer")
                command_to_exec.append("https://vidmoly.to/")
    
    # SETPLAY ÖZEL AYARLARI
    if "setplay. shop" in url:
        command_to_exec = []
        command_to_exec = [
            "yt-dlp",
            "--no-warnings",
            "--no-check-certificate",
            "--merge-output-format", "mp4",
            "--referer", "https://setplay.shop/player/index.php? data=4558dbb6f6f8bb2e16d03b85bde76e2c",
            "--add-header", "Accept: */*",
            "-j",
            url
        ]

    # SETPLAY ÖZEL AYARLARI
    if "anizmplayer.com" in url:
        command_to_exec = []
        command_to_exec = [
            "yt-dlp",
            "--no-warnings",
            "--no-check-certificate",
            "--merge-output-format", "mp4",
            "--add-header", "Accept: */*",
            "-j",
            url
        ]
    if "sn.hotlinger.com" in url: #dizilla için özel ayar
        command_to_exec = [] #Önceki Ayarları Sıfırla
        command_to_exec = [
            "yt-dlp",
            "--no-warnings",
            "--no-check-certificate",
            "--merge-output-format", "mp4",
            "--impersonate", "chrome",
            "--referer", "https://four.pichive.online/iframe.php?v=cb72985fabb353bd90d812e23e0018fb",
            "-j",
            url,
             ]

        if HTTP_PROXY != "":
            command_to_exec. append("--proxy")
            command_to_exec.append(HTTP_PROXY)
    
    LOGGER.info(command_to_exec)
    start = time.time()
    
    process = await asyncio.create_subprocess_exec(
        *command_to_exec,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    
    stdout, stderr = await process.communicate()
    e_response = stderr.decode().strip()
    LOGGER.info(e_response)
    t_response = stdout.decode().strip()
    
    if e_response and "nonnumeric port" not in e_response:
        error_message = e_response.replace(
            "please report this issue on  https://github.com/yt-dlp/yt-dlp/issues? q= , filling out the appropriate issue template. Confirm you are on the latest version using  yt-dlp -U",
            ""
        )
        if "This video is only available for registered users." in error_message:
            error_message += Translation.SET_CUSTOM_USERNAME_PASSWORD
        time.sleep(1)
        await send_message.edit_text(
            text=Translation.NO_VOID_FORMAT_FOUND.format(str(error_message)),
            disable_web_page_preview=True
        )
        return False
    
    if t_response: 
        await send_message.edit_text("Formatlar Ayıklanıyor...")
        x_reponse = t_response
        response_json = []
        if "\n" in x_reponse:
            for yu_r in x_reponse.split("\n"):
                response_json.append(json.loads(yu_r))
        else:
            response_json. append(json.loads(x_reponse))
        
        save_ytdl_json_path = os.path.join(
            DOWNLOAD_LOCATION,
            str(update.from_user.id) + random + ".json"
        )
        with open(save_ytdl_json_path, "w", encoding="utf8") as outfile:
            json.dump(response_json, outfile, ensure_ascii=False)
        
        inline_keyboard = []
        for current_r_json in response_json: 

            duration = None
            if "duration" in current_r_json:
                duration = current_r_json["duration"]
            if "formats" in current_r_json: 
                for formats in current_r_json["formats"]:
                    format_ext = formats.get("ext")
                    get_data = await db.get_blocked_exts(update.from_user.id)
                    if format_ext not in get_data:
                        continue 
                    format_id = formats.get("format_id")
                    format_string = formats.get("format_note")

                    if format_string is None:
                        format_string = formats.get("format")

                    approx_file_size = ""
                    if "filesize" in formats:
                        approx_file_size = humanbytes(formats["filesize"])
                    dipslay_str_uon = (
                            "🎬 "
                            + format_string
                            + " "
                            + approx_file_size
                            + " "
                            + format_ext
                            + " " 
                    ).replace("unknown", "")
                    cb_string_video = "{}|{}|{}|{}".format("video", format_id, format_ext, random)
                    ikeyboard = []
                    if "drive. google.com" in url:
                        ikeyboard = [
                            InlineKeyboardButton(
                                dipslay_str_uon,
                                callback_data=(cb_string_video).encode("UTF-8")
                            )
                        ]
                    else: 
                        if format_string is not None and not "audio only" in format_string:
                            ikeyboard = [
                                InlineKeyboardButton(
                                    dipslay_str_uon,
                                    callback_data=(cb_string_video).encode("UTF-8")
                                )
                            ]
                        elif format_string is not None and not "jpeg" in format_string:
                            await update.reply_text("Yok")
                        else:
                            ikeyboard = [
                                InlineKeyboardButton(
                                    dipslay_str_uon,
                                    callback_data=(cb_string_video).encode("UTF-8"),
                                )
                            ]
                    inline_keyboard.append(ikeyboard)
                if duration is not None:
                    cb_string_64 = "{}|{}|{}|{}".format("audio", "64k", "mp3", random)
                    cb_string_128 = "{}|{}|{}|{}".format("audio", "128k", "mp3", random)
                    cb_string = "{}|{}|{}|{}".format("audio", "320k", "mp3", random)
                    inline_keyboard.append(
                        [
                            InlineKeyboardButton(
                                "🎵 MP3 " + "(" + "64 kbps" + ")",
                                callback_data=cb_string_64.encode("UTF-8"),
                            ),
                            InlineKeyboardButton(
                                "🎵 MP3 " + "(" + "128 kbps" + ")",
                                callback_data=cb_string_128.encode("UTF-8"),
                            ),
                        ]
                    )
                    inline_keyboard.append(
                        [
                            InlineKeyboardButton(
                                "🎵 MP3 " + "(" + "320 kbps" + ")",
                                callback_data=cb_string. encode("UTF-8"),
                            )
                        ]
                    )
            else:
                format_id = current_r_json["format_id"]
                format_ext = current_r_json["ext"]
                cb_string_video = "{}|{}|{}|{}".format("file", format_id, format_ext, random)
                inline_keyboard. append(
                    [
                        InlineKeyboardButton(
                            "🗂 File", callback_data=(cb_string_video).encode("UTF-8")
                        )
                    ]
                )
            break
        inline_keyboard.append([InlineKeyboardButton("♨ İptal et", callback_data='close')])
        reply_markup = InlineKeyboardMarkup(inline_keyboard)
    else:
        # fallback for nonnumeric port a. k.a seedbox. io
        inline_keyboard = []
        cb_string_video = "{}={}={}={}".format("video", "OFL", "ENON", random)
        inline_keyboard.append([
            InlineKeyboardButton(
                "🗂 File",
                callback_data=(cb_string_video).encode("UTF-8")
            )
        ])
        inline_keyboard.append([InlineKeyboardButton("♨ İptal et", callback_data='close')])
        reply_markup = InlineKeyboardMarkup(inline_keyboard)
    
    thumbnail = DEF_THUMB_NAIL_VID_S
    thumbnail_image = DEF_THUMB_NAIL_VID_S
    
    if "thumbnail" in current_r_json and current_r_json["thumbnail"]:
        thumbnail_image = current_r_json["thumbnail"]
    
    # Thumbnail indir (aiohttp KALDIRILDI, requests kullanılıyor)
    thumb_image_path = None
    try:
        import requests
        thumb_path = os.path.join(DOWNLOAD_LOCATION, str(update.from_user.id) + random + ".webp")
        response = requests.get(thumbnail_image, stream=True, timeout=10)
        if response.status_code == 200:
            with open(thumb_path, 'wb') as f:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if chunk:
                        f.write(chunk)
            thumb_image_path = thumb_path
    except Exception as e:
        LOGGER. warning(f"Thumbnail indirilemedi: {e}")
        thumb_image_path = None
    
    # Thumbnail dönüştürme
    if thumb_image_path and os.path.exists(thumb_image_path):
        try:
            im = Image.open(thumb_image_path).convert("RGB")
            im.save(thumb_image_path. replace(".webp", ".jpg"), "jpeg")
            thumb_image_path = thumb_image_path.replace(".webp", ".jpg")
        except Exception as e:
            LOGGER.warning(f"Thumbnail dönüştürme başarısız: {e}")
    else:
        thumb_image_path = None
    
    # Format seçimi mesajı
    await send_message.edit_text(
        text=Translation.FORMAT_SELECTION,
        reply_markup=reply_markup,
        disable_web_page_preview=True
    )
