#!/usr/bin/env python3
"""itouchtv.cn（触电新闻 / 粤TV）解析 —— VPS Playwright worker。

页面 m.itouchtv.cn/video/<sid>?shareId=.. 是 Vue SPA，视频地址由签名接口返回：
  GET https://api.itouchtv.cn/newsservice/v13/newscontent?fromSource=share&sid=<sid>&shareId=..
  需要 X-ITOUCHTV-Ca-Signature（HmacMD5 + base64）等请求头，纯 HTTP 复现易失效，
故直接用真实浏览器打开分享页：
  1) 拦截 newscontent 响应，取 thisNews.videoUrl（video2-cloud.itouchtv.cn/...__hd.mp4）
  2) 兜底读页面 <video> 的 currentSrc
游客态即可，无需登录 Cookie。

对外暴露 resolve(url) 供守护进程 vdl_cookie_daemon.py 复用。
"""
import json
import re
import sys
import time
from urllib.parse import parse_qs, urlparse

UA_M = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


def _pick_sid(url: str) -> str:
    for pat in (r"/video/([0-9a-zA-Z]+)", r"/protrait-video/([0-9a-zA-Z]+)",
                r"/article/([0-9a-zA-Z]+)", r"/liveRich/([0-9a-zA-Z]+)"):
        m = re.search(pat, url or "")
        if m:
            return m.group(1)
    return ""


def _is_mp4(u: str) -> bool:
    try:
        return (urlparse(u or "").path or "").lower().endswith(".mp4")
    except Exception:
        return False


def _cover_of(raw) -> str:
    if not raw:
        return ""
    if isinstance(raw, dict):
        for k in ("L", "M", "S"):
            v = raw.get(k)
            if isinstance(v, list) and v:
                return str(v[0]).replace("\\/", "/")
        return ""
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{"):
            try:
                return _cover_of(json.loads(s))
            except Exception:
                pass
        return s.replace("\\/", "/")
    return ""


def resolve(url: str, timeout: int = 60) -> dict:
    from playwright.sync_api import sync_playwright

    video_urls = []
    meta = {"title": "", "cover": "", "duration": None, "sid": _pick_sid(url)}

    def _add(u: str):
        u = (u or "").strip()
        if not u or not u.startswith("http"):
            return
        if u not in video_urls:
            video_urls.append(u)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--mute-audio",
                  "--disable-blink-features=AutomationControlled"],
        )
        try:
            ctx = browser.new_context(
                user_agent=UA_M, viewport={"width": 390, "height": 844},
                locale="zh-CN", is_mobile=True, has_touch=True,
            )
            ctx.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = ctx.new_page()

            def _on_resp(resp):
                try:
                    u = resp.url or ""
                    if "newscontent" in u:
                        j = resp.json() or {}
                        news = j.get("thisNews") or {}
                        vu = (news.get("videoUrl") or j.get("videoUrl") or "").strip()
                        if vu:
                            _add(vu)
                        t = (news.get("title") or j.get("title") or "").strip()
                        if t and not meta["title"]:
                            meta["title"] = t
                        if not meta["cover"]:
                            meta["cover"] = _cover_of(news.get("coverUrl"))
                        if meta["duration"] is None:
                            for k in ("videoTimeLength", "duration", "videoDuration"):
                                v = news.get(k)
                                if isinstance(v, (int, float)) and v > 0:
                                    meta["duration"] = int(v)
                                    break
                        if not meta["sid"]:
                            meta["sid"] = str(news.get("sid") or news.get("id") or "")
                    elif _is_mp4(u):
                        _add(u)
                except Exception:
                    pass

            page.on("response", _on_resp)
            page.goto(url, wait_until="domcontentloaded", timeout=30000)

            deadline = time.time() + max(8, timeout - 15)
            while time.time() < deadline:
                try:
                    dom_vids = page.evaluate(
                        "() => Array.from(document.querySelectorAll('video')).flatMap(v => "
                        "[v.currentSrc, v.src, ...Array.from(v.querySelectorAll('source')).map(s => s.src)])"
                    ) or []
                    for v in dom_vids:
                        if v and _is_mp4(v):
                            _add(v)
                except Exception:
                    pass
                if video_urls:
                    break
                page.wait_for_timeout(1000)

            page_title = (page.title() or "").strip()
            if page_title:
                page_title = re.sub(r"\s*[-|｜]\s*(粤TV|触电新闻)\s*$", "", page_title).strip()
        finally:
            try:
                browser.close()
            except Exception:
                pass

    # 优先接口返回的 videoUrl（通常是 __hd.mp4），其次 DOM/网络里的 mp4
    url_out = video_urls[0] if video_urls else ""
    if not url_out:
        raise RuntimeError(
            "触电新闻页面未解析到视频（链接可能已失效、为图文内容或需要 App 内观看）"
        )

    title = meta["title"] or page_title or "触电新闻视频"
    duration = meta["duration"]
    return {
        "ok": True,
        "title": title,
        "duration": duration,
        "video_id": meta["sid"] or _pick_sid(url),
        "video_url": url_out,
        "webpage_url": url,
        "thumbnail": meta["cover"],
        "ext": "mp4",
        "http_headers": {"User-Agent": UA_M, "Referer": "https://m.itouchtv.cn/"},
    }


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    if not u:
        print("用法: python itouchtv_resolve.py <触电新闻链接>")
        sys.exit(1)
    try:
        print(json.dumps(resolve(u), ensure_ascii=False, indent=2))
    except Exception as e:
        print("FAIL:", str(e))
        sys.exit(2)
