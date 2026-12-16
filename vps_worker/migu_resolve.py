#!/usr/bin/env python3
"""咪咕视频（miguvideo.com）解析 —— ECS Playwright worker（2B 方案，2026-12-16）。

链路沿革：
  - 旧版（2026-11-14）走 v3 ``gateway/playurl/v3/play/playurl`` 取明文 + wasm 算
    ``ddCalcu``。该接口现已换代为 ``secret/v2/play/playurl?request=<加密串>``，
    响应 body 为 AES 加密 hex，旧方案失效。
  - 新版（本文件）**不逆向 AES/devId/signN**：让咪咕网页自己完成签名，我们只取结果：
      1) 打开移动详情页 ``m.miguvideo.com/m/detail/<id>``
      2) 拦截主文档，把反调试跳转函数 ``_0x35d2ed`` 替换成 ``return;``
         （该函数会把无头浏览器页面跳到 about:blank，非 headless 检测；
          有头 Xvfb 一样跳。仅本地改响应文本，不改咪咕站点）
      3) 点「继续观看」等播放按钮触发 playurl 请求
      4) 从 ``<video>.currentSrc`` / performance 资源 / gslb 响应取最终 m3u8
         （带 sv/encrypt 的完整签名地址，CDN 不绑来源 IP）

游客态公开视频即可，无需登录 Cookie；会员/版权受限内容明确报错，不做绕过。
对外 ``resolve(url, timeout=30, cookie="")`` 供 vdl_cookie_daemon.py 复用，
返回 dict 或抛 RuntimeError，契约与 finder/itouchtv 一致。
"""
import json
import re
import sys
import time
import urllib.parse

UA_M = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
MOBILE_DETAIL = "https://m.miguvideo.com/m/detail/"
REFERER = "https://m.miguvideo.com/"
# 反调试跳转函数：函数体内会 location 到 about:blank。精确命中后短路。
_ANTIDEBUG_FN = "function _0x35d2ed(){"


def _log(msg: str) -> None:
    print("[migu] " + msg, file=sys.stderr, flush=True)


def _vid(url: str) -> str:
    """从各形态链接提取内容 ID。"""
    m = re.search(r"/(?:m|p)/(?:detail|play|vertical)/([0-9a-zA-Z_]+)", url or "")
    if m:
        return m.group(1)
    for k in ("cid", "contId", "pid", "contentId"):
        m = re.search(r"[?&]" + k + r"=([0-9a-zA-Z_]+)", url or "")
        if m:
            return m.group(1)
    return ""


def _patch_doc(text: str) -> tuple:
    """废掉详情页反调试跳转；返回 (新文本, 命中次数)。"""
    n = text.count(_ANTIDEBUG_FN)
    if n:
        text = text.replace(_ANTIDEBUG_FN, _ANTIDEBUG_FN + "return;", 1)
    return text, n


def _cookie_kv(raw: str) -> dict:
    """把 cookie 文本转成 Playwright add_cookies 列表用的 dict。"""
    out = {}
    for part in (raw or "").replace("\n", ";").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v:
                out[k] = v
    return out


def _pick_stream(page, streams: list, meta: dict, deadline: float) -> str:
    """轮询 DOM / 资源 / 网络里的最终播放地址。"""
    while time.time() < deadline:
        try:
            vals = page.evaluate("""() => {
                const out = [];
                const vids = Array.from(document.querySelectorAll('video'));
                for (const v of vids) {
                    for (const x of [v.currentSrc, v.src,
                        ...Array.from(v.querySelectorAll('source')).map(s => s.src)]) {
                        if (x) out.push(x);
                    }
                    const d = v.duration;
                    if (isFinite(d) && d > 0) out.push('DURATION=' + Math.round(d));
                }
                for (const e of performance.getEntriesByType('resource')) {
                    if (e.name && (e.name.indexOf('.m3u8') >= 0 || e.name.indexOf('.mp4') >= 0)) out.push(e.name);
                }
                return out;
            }""") or []
            for v in vals:
                if isinstance(v, str) and v.startswith("DURATION=") and meta["duration"] is None:
                    try:
                        meta["duration"] = int(v.split("=", 1)[1])
                    except Exception:
                        pass
                elif (isinstance(v, str) and (".m3u8" in v or ".mp4" in v)
                      and ("miguvideo" in v or "cmvideo" in v)
                      and "iflyad" not in v and "ggv.cmvideo" not in v):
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
        raise RuntimeError("无法从链接识别咪咕视频 ID（支持 /m/detail/<id>、/p/detail/<id>、?cid=<id> 等）。")
    target = MOBILE_DETAIL + vid

    streams = []
    meta = {"title": "", "duration": None}
    play_errors = []
    patched = 0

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
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh']});"
            )
            if cookie:
                try:
                    kvs = _cookie_kv(cookie)
                    if kvs:
                        ctx.add_cookies([{"name": k, "value": v, "domain": ".miguvideo.com", "path": "/"}
                                         for k, v in kvs.items()])
                        _log("注入登录 Cookie %d 项" % len(kvs))
                except Exception as e:
                    _log("Cookie 注入失败(忽略): %s" % str(e)[:80])
            page = ctx.new_page()

            def _patch(route):
                nonlocal patched
                try:
                    resp = route.fetch()
                    body, n = _patch_doc(resp.text())
                    if n:
                        patched += 1
                    route.fulfill(response=resp, body=body)
                except Exception:
                    route.continue_()

            page.route("**/*", lambda r: _patch(r) if r.request.resource_type == "document" else r.continue_())

            def _on_resp(resp):
                u = resp.url or ""
                if "playurl" in u:
                    try:
                        j = resp.json() or {}
                        code = str(j.get("code") or "")
                        if code and code != "200":
                            play_errors.append("%s %s" % (code, j.get("message") or ""))
                    except Exception:
                        pass
                # gslb 调度响应体直接是最终 m3u8 地址文本（正片）
                if "gslb" in u or "playurl" in u:
                    try:
                        t = (resp.text() or "").strip()
                        if (t.startswith("http") and ".m3u8" in t
                                and "iflyad" not in t and "ggv.cmvideo" not in t):
                            if t not in streams:
                                streams.insert(0, t)
                    except Exception:
                        pass

            page.on("response", _on_resp)
            page.goto(target, wait_until="domcontentloaded", timeout=30000)
            # 移动页是 SPA，按钮要等 3~5s 才渲染；太早点击会点空
            page.wait_for_timeout(4000)

            # 点击「继续观看」触发 playurl → gslb。注意 [class*=play] 会命中
            # 贴片广告位（十几个），务必只点文案按钮，绝不泛点。
            clicked = False
            for sel in ("text=继续观看", "button:has-text('继续观看')"):
                try:
                    if page.locator(sel).count():
                        page.locator(sel).first.click(timeout=3000)
                        _log("点击播放按钮: " + sel)
                        clicked = True
                        break
                except Exception:
                    pass
            if not clicked:
                # 无「继续观看」按钮时（部分内容直接播放），等 DOM 视频自加载，不点广告位
                _log("未找到「继续观看」，等待页面自动加载正片")

            deadline = time.time() + max(10, timeout - 18)
            _pick_stream(page, streams, meta, deadline)

            try:
                pt = (page.title() or "").strip()
                pt = re.sub(r"\s*[-|｜]\s*咪咕视频\s*$", "", pt).strip()
                if pt and not meta["title"]:
                    meta["title"] = pt
            except Exception:
                pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    _log("反调试 patch=%d play_errors=%s streams=%d %s" % (patched, play_errors[:2], len(streams), [s[:130] for s in streams]))
    out = ""
    for s in streams:
        if "#EXTM3U" in s:  # 极少数情况直接拿到清单文本
            continue
        if ".m3u8" in s or ".mp4" in s:
            out = s
            break
    if not out:
        if any("COPYRIGHT" in e for e in play_errors):
            raise RuntimeError("咪咕该内容在网页端受版权/终端限制，无法在网页解析（版权限制不做绕过）")
        if any("OFFLINE" in e or "下线" in e for e in play_errors):
            raise RuntimeError("咪咕该内容已下线")
        raise RuntimeError("咪咕页面未解析到视频流（可能为直播/会员内容或页面改版）；请确认链接可在浏览器直接播放")

    return {
        "ok": True,
        "title": meta["title"] or "咪咕视频",
        "duration": meta["duration"],
        "video_id": vid,
        "video_url": out,
        "webpage_url": url,
        "thumbnail": "",
        "ext": "mp4",
        "protocol": "m3u8",
        "http_headers": {"User-Agent": UA_M, "Referer": REFERER, "Origin": "https://m.miguvideo.com"},
    }


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    ck = sys.argv[2] if len(sys.argv) > 2 else ""
    if not u:
        print("用法: python migu_resolve.py <咪咕链接> [cookie文本]", file=sys.stderr)
        sys.exit(1)
    try:
        print(json.dumps(resolve(u, cookie=ck), ensure_ascii=False, indent=2))
    except Exception as e:
        print("FAIL:", str(e), file=sys.stderr)
        sys.exit(2)
