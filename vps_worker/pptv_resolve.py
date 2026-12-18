#!/usr/bin/env python3
"""PPTV（v.pptv.com）解析 —— ECS Playwright worker。

链路：
  1) 打开播放页 https://v.pptv.com/show/<id>.html（桌面 UA）
  2) PPTV 播放器自己完成 oneplay.api.pptv.com/ups-service/play 的 RSA+3DES
     加密签名（裸拼 playlink 会返回 errorCode=103 encrypt error），
     我们只截结果：播放器拿到签名后请求的 *.m3u8 / mp4 直链
  3) 从页面 <video>.currentSrc / performance 资源 / 网络响应里取最终流地址

游客态公开视频可解；会员/版权受限内容明确报错，不做绕过。
对外 resolve(url, timeout=60, cookie="")，返回 dict 或抛 RuntimeError。
"""
import json
import re
import sys
import time
import urllib.parse

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
SHOW = "https://v.pptv.com/show/%s.html"
REFERER = "https://v.pptv.com/"

# 广告/测速/点击统计类，一律排除
_BAD = ("ssac.suning", "webcollect", "statistics", "advert", "/ad/", "tracker")


def _log(msg: str) -> None:
    print("[pptv] " + msg, file=sys.stderr, flush=True)


def _vid(url: str) -> str:
    """从各形态链接提取内容 ID（v.pptv.com/show/<id>.html 为主）。"""
    m = re.search(r"/show/([0-9A-Za-z]+)\.html", url or "")
    if m:
        return m.group(1)
    for k in ("id", "vid", "channelId"):
        m = re.search(r"[?&]" + k + r"=([0-9A-Za-z]+)", url or "")
        if m:
            return m.group(1)
    return ""


def _cookie_kv(raw: str) -> dict:
    out = {}
    for part in (raw or "").replace("\n", ";").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v:
                out[k] = v
    return out


def _is_stream(u: str) -> bool:
    low = (u or "").lower()
    if ".m3u8" not in low and ".mp4" not in low:
        return False
    if any(b in low for b in _BAD):
        return False
    return True


def _pick_stream(page, streams: list, meta: dict, deadline: float) -> str:
    while time.time() < deadline:
        try:
            vals = page.evaluate("""() => {
                const out = [];
                for (const v of Array.from(document.querySelectorAll('video'))) {
                    for (const x of [v.currentSrc, v.src,
                        ...Array.from(v.querySelectorAll('source')).map(s => s.src)]) {
                        if (x) out.push(x);
                    }
                    const d = v.duration;
                    if (isFinite(d) && d > 0) out.push('DURATION=' + Math.round(d));
                }
                for (const e of performance.getEntriesByType('resource')) {
                    if (e.name) out.push(e.name);
                }
                return out;
            }""") or []
            for v in vals:
                if isinstance(v, str) and v.startswith("DURATION=") and meta["duration"] is None:
                    try:
                        meta["duration"] = int(v.split("=", 1)[1])
                    except Exception:
                        pass
                elif isinstance(v, str) and _is_stream(v) and "blob:" not in v:
                    if v not in streams:
                        streams.append(v)
        except Exception:
            pass
        if streams:
            return streams[0]
        page.wait_for_timeout(1000)
    return ""


def resolve(url: str, timeout: int = 60, cookie: str = "") -> dict:
    from playwright.sync_api import sync_playwright

    vid = _vid(url)
    if not vid:
        raise RuntimeError("无法从链接识别 PPTV 视频 ID（需要 v.pptv.com/show/<id>.html 形式）。")
    target = SHOW % vid

    streams = []
    meta = {"title": "", "duration": None}
    play_errors = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--mute-audio",
                  "--disable-blink-features=AutomationControlled",
                  "--autoplay-policy=no-user-gesture-required"],
        )
        try:
            ctx = browser.new_context(
                user_agent=UA, viewport={"width": 1366, "height": 768},
                locale="zh-CN",
            )
            ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh']});"
            )
            if cookie:
                try:
                    kvs = _cookie_kv(cookie)
                    if kvs:
                        ctx.add_cookies([{"name": k, "value": v, "domain": ".pptv.com", "path": "/"}
                                         for k, v in kvs.items()])
                        _log("注入登录 Cookie %d 项" % len(kvs))
                except Exception as e:
                    _log("Cookie 注入失败(忽略): %s" % str(e)[:80])
            page = ctx.new_page()

            def _on_resp(resp):
                u = resp.url or ""
                if "oneplay.api.pptv.com" in u or "ups-service/play" in u:
                    try:
                        j = resp.json() or {}
                        ec = j.get("errorCode")
                        if ec and str(ec) != "0":
                            play_errors.append("%s %s" % (ec, j.get("message") or ""))
                    except Exception:
                        pass
                if _is_stream(u) and "blob:" not in u:
                    if u not in streams:
                        streams.append(u)

            page.on("response", _on_resp)
            page.goto(target, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)

            # 页面有自动播放；若未起播，点一下播放器区域触发（不点广告位文案）
            if not streams:
                for sel in (".vplayer-play", ".play-btn", "video", "#player"):
                    try:
                        if page.locator(sel).count():
                            page.locator(sel).first.click(timeout=2000, force=True)
                            _log("点击播放元素: " + sel)
                            break
                    except Exception:
                        pass

            deadline = time.time() + max(10, timeout - 18)
            _pick_stream(page, streams, meta, deadline)

            try:
                pt = (page.title() or "").strip()
                pt = re.sub(r"\s*[-|｜_]\s*(PPTV|PP视频|pptv).*$", "", pt, flags=re.I).strip()
                if pt and not meta["title"]:
                    meta["title"] = pt
            except Exception:
                pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    _log("play_errors=%s streams=%d %s" % (play_errors[:2], len(streams), [s[:130] for s in streams]))
    out = ""
    for s in streams:
        if "#EXTM3U" in s:
            continue
        if ".m3u8" in s or ".mp4" in s:
            out = s
            break
    if not out:
        if any("103" in e or "encrypt" in e for e in play_errors):
            raise RuntimeError("PPTV 播放接口签名校验失败（播放器未成功取流），请确认链接可在浏览器直接播放")
        raise RuntimeError("PPTV 页面未解析到视频流（可能为直播/会员/版权受限内容或页面改版）")

    return {
        "ok": True,
        "title": meta["title"] or "PPTV视频",
        "duration": meta["duration"],
        "video_id": vid,
        "video_url": out,
        "webpage_url": url,
        "thumbnail": "",
        "ext": "mp4",
        "protocol": "m3u8",
        "http_headers": {"User-Agent": UA, "Referer": REFERER, "Origin": "https://v.pptv.com"},
    }


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    ck = sys.argv[2] if len(sys.argv) > 2 else ""
    if not u:
        print("用法: python pptv_resolve.py <PPTV链接> [cookie文本]", file=sys.stderr)
        sys.exit(1)
    try:
        print(json.dumps(resolve(u, cookie=ck), ensure_ascii=False, indent=2))
    except Exception as e:
        print("FAIL:", str(e), file=sys.stderr)
        sys.exit(2)
