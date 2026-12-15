#!/usr/bin/env python3
"""static.nfnews.com（南方+）解析 —— 纯 HTTP 为主，直播分享页用 Playwright 兜底。

南方+ 文章/视频详情页（https://static.nfnews.com/content/YYYYMM/DD/cXXXXXXX.html）
是服务端渲染的普通 HTML，播放器占位节点直接带 mp4 直链：
  <div class="vi_poster" data-src="https://vod.nfnews.com/...-sd-nbv1.mp4">
标题/封面在 <title>/og:title、data-original 里，无需登录态、无需签名。

直播分享页（static.nfnews.com/apptpl/liveToShare.html?id=XXXXXX）是 Vue SPA，
HTML 只有壳，走 Playwright 监听 m3u8/mp4 媒体响应兜底。

对外暴露 resolve(url) 供守护进程 vdl_cookie_daemon.py 复用。
"""
import gzip
import html as _html
import re
import sys
import time
import urllib.request
from urllib.parse import parse_qs, urlparse

UA_M = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

_MP4_ANY_RE = re.compile(r"https?://[^\"'\s<>]+?\.mp4(?:\?[^\"'\s<>]*)?", re.I)
_M3U8_ANY_RE = re.compile(r"https?://[^\"'\s<>]+?\.m3u8(?:\?[^\"'\s<>]*)?", re.I)


def _http_get(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA_M,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "ignore"), r.geturl()


def _clean_title(t: str) -> str:
    t = _html.unescape(t or "").strip()
    t = re.sub(r"[_|｜\-]\s*南方(plus|网|\+)?.*$", "", t).strip()
    return t.rstrip("_|｜- \t")


def _title_of(html_text: str) -> str:
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)',
                  html_text, re.I)
    if not m:
        m = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
                      html_text, re.I)
    if m:
        t = _clean_title(m.group(1))
        if t:
            return t
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.I | re.S)
    return _clean_title(m.group(1)) if m else ""


def _thumb_of(html_text: str) -> str:
    for pat in (r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                r'data-original=["\'](https?://[^"\']+)'):
        m = re.search(pat, html_text, re.I)
        if m:
            return _html.unescape(m.group(1))
    return ""


def _vid_of(final_url: str) -> str:
    m = re.search(r"/(c\d+)\.html", final_url or "")
    if m:
        return m.group(1)
    try:
        q = parse_qs(urlparse(final_url or "").query)
        if q.get("id"):
            return q["id"][0]
    except Exception:
        pass
    return ""


def _pick_media(html_text: str):
    """从页面 HTML 提取最可能的视频直链，返回 (url, ext) 或 None。"""
    for pat in (
        r'data-src=["\'](https?://[^"\']+?\.mp4[^"\']*)',
        r'data-video(?:-src|-url)?=["\'](https?://[^"\']+?)["\']',
        r'<video[^>]+src=["\'](https?://[^"\']+?)["\']',
        r'<source[^>]+src=["\'](https?://[^"\']+?)["\']',
        r'"video_?url"\s*:\s*"(https?://[^"]+)"',
        r'"play_?url"\s*:\s*"(https?://[^"]+)"',
    ):
        m = re.search(pat, html_text, re.I)
        if m:
            u = _html.unescape(m.group(1)).replace("\\/", "/")
            if u.lower().split("?")[0].endswith(".m3u8"):
                return u, "m3u8"
            return u, "mp4"
    m = _MP4_ANY_RE.search(html_text)
    if m:
        return _html.unescape(m.group(0)), "mp4"
    m = _M3U8_ANY_RE.search(html_text)
    if m:
        return _html.unescape(m.group(0)), "m3u8"
    return None


def _resolve_live(url: str, timeout: int):
    """直播分享页（Vue SPA）：Playwright 监听媒体请求，返回 (url, ext, title)。"""
    from playwright.sync_api import sync_playwright

    hits = []

    def _add(u: str):
        if u and u not in hits:
            hits.append(u)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--mute-audio", "--disable-blink-features=AutomationControlled"],
        )
        try:
            ctx = browser.new_context(
                user_agent=UA_M, viewport={"width": 414, "height": 896},
                locale="zh-CN", is_mobile=True, has_touch=True,
            )
            ctx.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = ctx.new_page()

            def _on_resp(resp):
                try:
                    u = resp.url or ""
                    path = u.split("?")[0].lower()
                    if path.endswith(".m3u8") or path.endswith(".mp4") or path.endswith(".flv"):
                        _add(u)
                except Exception:
                    pass

            page.on("response", _on_resp)
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            deadline = time.time() + max(8, timeout - 15)
            while time.time() < deadline and not hits:
                page.wait_for_timeout(1000)
            title = (page.title() or "").strip()
            if title and title not in ("南方+直播",):
                pass
        finally:
            try:
                browser.close()
            except Exception:
                pass
    if not hits:
        raise RuntimeError("南方+直播分享页未捕获到视频流（可能直播已结束或需在 App 内观看）")
    # 优先 m3u8（直播主源），其次 mp4
    for u in hits:
        if ".m3u8" in u.lower():
            return u, "m3u8", title
    for u in hits:
        return u, "mp4", title
    raise RuntimeError("南方+直播分享页未捕获到视频流")


def resolve(url: str, timeout: int = 60) -> dict:
    try:
        html_text, final_url = _http_get(url, timeout=min(25, max(10, timeout)))
    except Exception as e:
        raise RuntimeError("南方+页面请求失败：%s" % str(e)[:160])

    vid = _vid_of(final_url)
    title = _title_of(html_text)
    thumb = _thumb_of(html_text)
    picked = _pick_media(html_text)

    if picked:
        media, ext = picked
        return {
            "ok": True,
            "title": title or "南方+视频",
            "duration": None,
            "video_id": vid,
            "video_url": media,
            "webpage_url": final_url or url,
            "thumbnail": thumb,
            "ext": ext,
            "http_headers": {"User-Agent": UA_M, "Referer": "https://static.nfnews.com/"},
        }

    # 直播分享页 / 纯 SPA 壳 → Playwright 兜底
    low = (final_url or url).lower()
    if "livetoshare" in low or "live" in low or len(html_text) < 5000:
        media, ext, live_title = _resolve_live(final_url or url, timeout)
        return {
            "ok": True,
            "title": title or live_title or "南方+直播",
            "duration": None,
            "video_id": vid,
            "video_url": media,
            "webpage_url": final_url or url,
            "thumbnail": thumb,
            "ext": ext,
            "http_headers": {"User-Agent": UA_M, "Referer": "https://static.nfnews.com/"},
        }

    raise RuntimeError("南方+页面未找到视频（可能是纯图文页或视频已下线）")


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    if not u:
        print("用法: python nfnews_resolve.py <南方+链接>")
        sys.exit(1)
    import json
    try:
        print(json.dumps(resolve(u), ensure_ascii=False, indent=2))
    except Exception as e:
        print("FAIL:", str(e))
        sys.exit(2)
