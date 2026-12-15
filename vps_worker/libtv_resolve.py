#!/usr/bin/env python3
"""libtv.com（LibTV，AI 视频创作作品分享）解析 —— 纯 HTTP。

作品页 https://www.libtv.com/detail/<templateUuid> 是 Next.js SSR，HTML 内嵌
RSC 数据（JSON 里的引号被二次转义成 \\"），含：
  finalOutput → 合成成片 mp4 直链（libtv-res.liblib.art，实测 200 application/octet-stream）
  coverUrl    → 封面图
  name        → 作品名
另有 master.m3u8 / 720p/index.m3u8 等分档清单，finalOutput 缺失时才退回 m3u8。

无需登录态、无需签名。对外暴露 resolve(url) 供 vdl_cookie_daemon.py 复用。
"""
import html as _html
import json
import re
import sys
import urllib.request
from urllib.parse import urlparse

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def _unescape(v: str) -> str:
    if not v:
        return ""
    v = v.replace("\\u002F", "/").replace("\\/", "/")
    v = v.replace('\\"', '"').replace("\\\\", "\\")
    return _html.unescape(v).strip()


def _http_get(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _abs_url(u: str) -> str:
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return "https://www.libtv.com" + u
    return u


def _field(html_text: str, key: str, scope_start: int = 0):
    """在（转义或未转义的）RSC 负载里取 key 的字符串值，返回 (value, 位置)。"""
    seg = html_text[scope_start:]
    pat = re.escape(key) + r'\\{0,2}"\s*:\s*\\{0,2}"([^"\\]+)'
    m = re.search(pat, seg)
    if not m:
        return "", -1
    return _unescape(m.group(1)), scope_start + m.start()


def _pick_id(url: str) -> str:
    m = re.search(r"/detail/([0-9a-zA-Z]+)", url or "")
    if m:
        return m.group(1)
    m = re.search(r"/work/([0-9a-zA-Z]+)", url or "")
    if m:
        return m.group(1)
    try:
        p = urlparse(url or "")
        q = re.search(r"(?:templateUuid|uuid|id)=([0-9a-zA-Z]+)", p.query or "")
        if q:
            return q.group(1)
    except Exception:
        pass
    return ""


def resolve(url: str, timeout: int = 60) -> dict:
    if "libtv.com" not in (url or "").lower():
        raise RuntimeError("不是 LibTV 链接")
    try:
        html_text = _http_get(url, timeout=min(25, max(10, timeout)))
    except Exception as e:
        raise RuntimeError("LibTV 页面请求失败：%s" % str(e)[:160])

    vid = _pick_id(url)
    # 作品名 / 封面 / 成片都在 initialDetail 里，尽量限定在该区块取，避免抓到无关字段
    scope = html_text.find("initialDetail")
    if scope < 0:
        scope = 0
    name, _ = _field(html_text, "name", scope)
    cover, _ = _field(html_text, "coverUrl", scope)
    final, _ = _field(html_text, "finalOutput", scope)
    extra = []
    if not final:
        final, _ = _field(html_text, "finalOutput", 0)
    if not cover:
        cover, _ = _field(html_text, "coverUrl", 0)
    if not name:
        name, _ = _field(html_text, "name", 0)
        # 避开 Next.Metadata 这类框架字段
        if name in ("Next.Metadata",):
            name = ""

    media = _abs_url(final)
    ext = "mp4"
    if not media:
        # 退回 m3u8 分档清单（HTML 里可能以裸 URL 或转义形式出现）
        m = re.search(r"https?://[^\"'\s<>\\]+?master\.m3u8", html_text)
        if not m:
            m = re.search(r"https?://[^\"'\s<>\\]+?\.m3u8", html_text)
        if m:
            media = _unescape(m.group(0))
            ext = "m3u8"
        else:
            extra = re.findall(r"https?://[^\"'\s<>\\]+?\.mp4", html_text)
            if extra:
                media = _unescape(extra[0])
                ext = "mp4"
    if not media:
        raise RuntimeError("LibTV 作品页未找到成片地址（作品可能未发布/已下架或链接不是作品详情页）")
    media = _abs_url(media)

    if not name:
        m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.I | re.S)
        t = _html.unescape(m.group(1)).strip() if m else ""
        name = t if t and "LibTV" not in t else "LibTV作品"

    return {
        "ok": True,
        "title": name,
        "duration": None,
        "video_id": vid,
        "video_url": media,
        "webpage_url": "https://www.libtv.com/detail/" + vid if vid else url,
        "thumbnail": _abs_url(cover),
        "ext": ext,
        "http_headers": {"User-Agent": UA, "Referer": "https://www.libtv.com/"},
    }


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    if not u:
        print("用法: python libtv_resolve.py <LibTV作品链接>")
        sys.exit(1)
    try:
        print(json.dumps(resolve(u), ensure_ascii=False, indent=2))
    except Exception as e:
        print("FAIL:", str(e))
        sys.exit(2)
