#!/usr/bin/env python3
"""优酷（youku.com）解析 —— ECS Playwright worker（内嵌播放器）。

链路（2026-12-19 实测）：
  1) ECS 出口访问 PC 播放页 v.youku.com 会被 `cloud_ip_bl` 反爬页拦截，但
     `https://player.youku.com/embed/<vid>` 内嵌播放器可正常加载；
  2) 内嵌播放器自行生成 UPS 签名 `ckey` 并请求 `ups.youku.com/ups/get.json`；
     截两样东西：
       - UPS 请求 URL 里的 ckey/utid（跨视频通用，写回公共池后直连 UPS 通道可复用）
       - `<video>.currentSrc` / UPS 响应里的最终视频流
  3) 返回 dict（含 ckey 供调用方写池）。

游客态即可解析公开免费视频；会员/付费内容由 UPS 返回受限，明确报错不做绕过。
对外 resolve(url, timeout=60, cookie="")，返回 dict 或抛 RuntimeError。
"""
import json
import re
import sys
import time
import urllib.parse

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
EMBED = "https://player.youku.com/embed/%s"
REFERER = "https://player.youku.com/"

_BAD = ("mmstat", "tanx", "cnzz", "google-analytics", "doubleclick", "umeng")


def _log(msg: str) -> None:
    print("[youku] " + msg, file=sys.stderr, flush=True)


def _vid(url: str) -> str:
    """从各形态链接提取内容 ID（v.youku.com/v_show/id_<vid>.html / embed/<vid>）。"""
    m = re.search(r"/id_([A-Za-z0-9=]+)", url or "")
    if m:
        return m.group(1)
    m = re.search(r"/embed/([A-Za-z0-9=]+)", url or "")
    if m:
        return m.group(1)
    m = re.search(r"[?&](?:vid|videoId)=([A-Za-z0-9=]+)", url or "")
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
    if low.startswith("blob:"):
        return False
    return not any(b in low for b in _BAD)


def _parse_ups_body(body: str) -> dict:
    """内嵌播放器的 UPS 响应可能是 JSONP（youkuPlayer_call_xxx({...})）。"""
    s = (body or "").strip()
    if not s.startswith("{"):
        m = re.search(r"\((\{.*\})\)\s*;?\s*$", s, re.S)
        if m:
            s = m.group(1)
    try:
        d = json.loads(s)
    except Exception:
        return {}
    return d if isinstance(d, dict) else {}


def _stream_from_ups(d: dict) -> list:
    """从 UPS 响应里提取候选流（按清晰度降序）。"""
    dd = d.get("data") or {}
    out = []
    for key in ("streams", "stream"):
        for s in (dd.get(key) or []):
            if not isinstance(s, dict):
                continue
            u = s.get("m3u8_url") or s.get("playurl") or s.get("url") or ""
            if u and (u.startswith("http://") or u.startswith("https://")):
                out.append((int(s.get("height") or 0), u))
    out.sort(key=lambda x: x[0], reverse=True)
    return [u for _, u in out]


def _pick_video_src(page, vid: str, secs: float) -> str:
    """读 <video>.currentSrc；优先匹配当前 vid / 总时长，避开贴片广告。"""
    try:
        vals = page.evaluate("""() => {
            const out = [];
            for (const v of Array.from(document.querySelectorAll('video'))) {
                out.push([v.currentSrc || v.src || '', isFinite(v.duration) ? v.duration : 0]);
            }
            return out;
        }""") or []
    except Exception:
        return ""
    qv = urllib.parse.quote(vid, safe="") if vid else ""
    cand = ""
    for src, dur in vals:
        if not src or not src.startswith("http") or "blob:" in src:
            continue
        hit = (vid and (vid in src or (qv and qv in src))) or (
            secs > 0 and ("tr=%d" % int(secs) in src or abs((dur or 0) - secs) <= 2))
        if hit:
            return src
        if not cand and _is_stream(src):
            cand = src
    return cand


def resolve(url: str, timeout: int = 60, cookie: str = "") -> dict:
    from playwright.sync_api import sync_playwright

    vid = _vid(url)
    if not vid:
        raise RuntimeError("无法从链接识别优酷视频 ID（需要 v.youku.com/v_show/id_<id>.html 形式）。")
    target = EMBED % vid

    cap = {"ckey": "", "utid": "", "err": "", "title": "", "seconds": 0.0}
    candidates: list = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--mute-audio",
                  "--disable-blink-features=AutomationControlled",
                  "--autoplay-policy=no-user-gesture-required"],
        )
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 768},
                                      locale="zh-CN")
            ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh']});"
            )
            if cookie:
                try:
                    kvs = _cookie_kv(cookie)
                    if kvs:
                        ctx.add_cookies([{"name": k, "value": v, "domain": ".youku.com", "path": "/"}
                                         for k, v in kvs.items()])
                        _log("注入 Cookie %d 项" % len(kvs))
                except Exception as e:
                    _log("Cookie 注入失败(忽略): %s" % str(e)[:80])
            page = ctx.new_page()

            def _on_req(req):
                u = req.url or ""
                if "ups.youku.com/ups/get.json" in u:
                    try:
                        q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
                        if not cap["ckey"]:
                            cap["ckey"] = (q.get("ckey") or [""])[0]
                        if not cap["utid"]:
                            cap["utid"] = (q.get("utid") or [""])[0]
                    except Exception:
                        pass
                elif _is_stream(u) and u not in candidates:
                    candidates.append(u)

            def _on_resp(resp):
                u = resp.url or ""
                if "ups.youku.com/ups/get.json" not in u:
                    return
                try:
                    d = _parse_ups_body(resp.text())
                except Exception:
                    return
                dd = d.get("data") or {}
                err = dd.get("error") or {}
                if isinstance(err, dict) and err.get("code"):
                    cap["err"] = "%s %s" % (err.get("code"), err.get("note") or "")
                v = dd.get("video") or {}
                if v.get("title"):
                    cap["title"] = str(v.get("title"))
                try:
                    cap["seconds"] = float(v.get("seconds") or 0)
                except Exception:
                    pass
                for s in _stream_from_ups(d):
                    if s not in candidates:
                        candidates.append(s)

            page.on("request", _on_req)
            page.on("response", _on_resp)
            page.goto(target, wait_until="domcontentloaded", timeout=30000)

            deadline = time.time() + max(12, timeout - 12)
            src = ""
            while time.time() < deadline:
                src = _pick_video_src(page, vid, cap["seconds"])
                if src:
                    break
                if not candidates:
                    # 还没出流：点一下视频区域触发播放（不点广告）
                    try:
                        if page.locator("video").count():
                            page.locator("video").first.click(timeout=800, force=True)
                    except Exception:
                        pass
                page.wait_for_timeout(1000)
            if not src:
                # 退而取 UPS 流（经 vid 匹配或最高清晰度）
                qv = urllib.parse.quote(vid, safe="")
                for u in candidates:
                    if vid in u or qv in u:
                        src = u
                        break
                if not src and candidates:
                    src = candidates[0]
            try:
                pt = (page.title() or "").strip()
                if pt and pt not in ("优酷视频云", "优酷视频", "优酷") and not cap["title"]:
                    cap["title"] = pt
            except Exception:
                pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    _log("ckey_len=%d utid=%s candidates=%d err=%s" % (
        len(cap["ckey"]), cap["utid"], len(candidates), cap["err"]))
    if not src:
        if cap["err"]:
            raise RuntimeError("优酷内嵌播放器未返回可播放流（UPS：%s）" % cap["err"][:120])
        raise RuntimeError("优酷内嵌播放器未解析到视频流（可能为会员/版权受限内容或页面改版）")

    is_hls = ".m3u8" in src.lower()
    return {
        "ok": True,
        "title": cap["title"] or "优酷视频",
        "duration": int(cap["seconds"]) if cap["seconds"] else None,
        "video_id": vid,
        "video_url": src,
        "webpage_url": url,
        "thumbnail": "",
        "ext": "mp4",
        "protocol": "m3u8_native" if is_hls else "https",
        "http_headers": {"User-Agent": UA, "Referer": REFERER},
        "ckey": cap["ckey"],
        "utid": cap["utid"],
    }


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    ck = sys.argv[2] if len(sys.argv) > 2 else ""
    if not u:
        print("用法: python youku_resolve.py <优酷链接> [cookie文本]", file=sys.stderr)
        sys.exit(1)
    try:
        print(json.dumps(resolve(u, cookie=ck), ensure_ascii=False, indent=2))
    except Exception as e:
        print("FAIL:", str(e), file=sys.stderr)
        sys.exit(2)
