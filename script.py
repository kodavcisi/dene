from playwright.sync_api import sync_playwright

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"

def click_play_everywhere(page):
    """Videoyu oynatmak için gerekli alanlara tıklar"""
    selectors = [
        "button:has-text('Play')", "button:has-text('PLAY')",
        ".vjs-big-play-button", ".jw-icon-playback", ".play",
        "video", "iframe", "#player"
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0:
                loc.click(timeout=800)
                page.wait_for_timeout(200)
        except Exception:
            pass
    try:
        vs = page.viewport_size
        if vs:
            page.mouse.click(vs["width"] // 2, vs["height"] // 2)
            page.wait_for_timeout(200)
    except Exception:
        pass
    for fr in page.frames:
        if fr == page.main_frame:
            continue
        try:
            fr.click(".vjs-big-play-button", timeout=400)
        except Exception:
            pass

def main(episode_url: str):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 720})

        state = {"m3u8_url": None}

        # Ağ trafiğini dinle ve m3u8 isteğini yakala
        def route_handler(route, request):
            url = request.url
            if ".m3u8" in url or ".mp4" in url:
                if not state["m3u8_url"] or "master" in url or "index" in url:
                    state["m3u8_url"] = url
                    
                    # DİKKAT: Tarayıcının bu linki tüketmesini (token yakmasını) engelliyoruz!
                    route.abort()
                    return
            route.continue_()

        context.route("**/*", route_handler)

        page = context.new_page()
        print(f"[+] Sayfa açılıyor: {episode_url}")
        page.goto(episode_url, wait_until="domcontentloaded", timeout=90000)

        print("[+] Videoyu başlatmak için tıklamalar yapılıyor (Taze m3u8 linki bekleniyor)...")
        
        # Link düşene kadar tıklamaya devam et
        for _ in range(40):
            if state["m3u8_url"]:
                break
            click_play_everywhere(page)
            page.wait_for_timeout(1000)

        # Tarayıcıyı kapat
        context.unroute("**/*", route_handler)
        context.close()
        browser.close()

        # Sadece temiz linki ekrana bas
        if state["m3u8_url"]:
            print("\n" + "="*80)
            print("🚀 BAŞARIYLA BULUNDU - M3U8 LİNKİ (KULLANILMAMIŞ TAZE TOKEN):")
            print(state["m3u8_url"])
            print("="*80 + "\n")
        else:
            print("[-] Maalesef ağ trafiğinde .m3u8 veya .mp4 uzantılı bir dosya yakalanamadı.")


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print('Kullanım: python3 script.py "https://dizilla.to/...."')
        raise SystemExit(2)
    main(sys.argv[1].strip())
