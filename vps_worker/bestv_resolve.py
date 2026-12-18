"""百视TV（bestv.com.cn）视频解析 —— VPS Playwright worker。

百视TV 播放页（/web/play/{vid}）是 Next.js SPA，web 端播放地址由内部
wasm 函数 window.makepreviewquery(vid) 生成签名参数 s，再请求
  /api/source/preview.m3u8?s={s}
返回 HLS（m3u8）流。纯 requests 无法复现 wasm 签名，故走 Playwright：
打开播放页 → 等 wasm 就绪 → 调它拿 s → 拼 m3u8 URL。

⚠️ 游客态 `preview.m3u8` 只给试看：清单仅 1 个 9s 分片（分片 URL 带
`userid=guest`）。**带登录 Cookie 时**播放页会改走全量接口：
  /api/source/video?vid={vid}&epid={epid}  → {Code:0, Data:"<加密串>"}
再用页面 wasm `window.decrypt(Data)` 解出完整正片 m3u8（prime.m3u8，
`userid=<ClientID>`，实测《打过长江去》时长 5708s）。本 worker 优先走
Cookie 全量路径；无 Cookie / 全量失败才回退 preview 并在拿到试看片段时
明确报错，避免用户把 9s 当完整片。
"""
import json
import re
import sys
import urllib.request

try:
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover
    sync_playwright = None

_REFERER = "https://www.bestv.com.cn/"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _pick_vid(url: str):
    m = re.search(r"/play/(\d+)", url) or re.search(r"vid=?(\d+)", url, re.I)
    return m.group(1) if m else ""


def _cookie_kv(raw: str) -> dict:
    out = {}
    for part in (raw or "").replace("\n", ";").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v:
                out[k] = v
    return out


def _fetch_title(vid: str) -> str:
    try:
        api = f"https://www.bestv.com.cn/api/v/{vid}"
        req = urllib.request.Request(
            api, headers={"User-Agent": _UA, "Referer": _REFERER}
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        data = d.get("Data") or {}
        return (data.get("Title") or "")[:150]
    except Exception:
        return ""


def _m3u8_total_sec(body: str) -> float:
    infs = re.findall(r"#EXTINF:\s*([0-9.]+)", body or "")
    return sum(float(x) for x in infs)


def _probe_manifest(m3u8_url: str) -> float:
    """返回清单 EXTINF 总时长；失败返回 0（不阻断）。"""
    try:
        req = urllib.request.Request(
            m3u8_url, headers={"User-Agent": _UA, "Referer": _REFERER}
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            return _m3u8_total_sec(r.read().decode("utf-8", "replace"))
    except Exception:
        return 0.0


def resolve(url: str, timeout: int = 60, cookie: str = "") -> dict:
    if sync_playwright is None:
        return {"ok": False, "error": "Playwright 未安装"}

    vid = _pick_vid(url)
    if not vid:
        return {"ok": False, "error": "无法从链接提取百视TV视频ID"}

    m3u8_url = ""
    full_url = ""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--mute-audio"])
        ctx = browser.new_context(user_agent=_UA, viewport={"width": 1280, "height": 800})
        if cookie:
            try:
                kvs = _cookie_kv(cookie)
                if kvs:
                    ctx.add_cookies([
                        {"name": k, "value": v, "domain": ".bestv.com.cn", "path": "/"}
                        for k, v in kvs.items()
                    ])
            except Exception:
                pass
        page = ctx.new_page()
        try:
            page.goto(
                f"https://www.bestv.com.cn/web/play/{vid}",
                wait_until="domcontentloaded",
                timeout=timeout * 1000,
            )
        except Exception:
            pass

        # 等 window.makepreviewquery 就绪（wasm 注入）
        try:
            page.wait_for_function(
                "typeof window.makepreviewquery === 'function'", timeout=20000
            )
        except Exception:
            browser.close()
            return {"ok": False, "error": "百视TV播放器未初始化（wasm 未加载）"}

        # 带登录态：走全量接口 /api/source/video + wasm decrypt
        if cookie:
            try:
                page.wait_for_function(
                    "typeof window.decrypt === 'function'", timeout=15000
                )
            except Exception:
                pass
            try:
                full_url = page.evaluate(
                    """async (vid) => {
                        for (const epid of ["", "0"]) {
                            try {
                                const r = await fetch(
                                    "/api/source/video?vid=" + encodeURIComponent(vid)
                                    + "&epid=" + encodeURIComponent(epid),
                                    {credentials: "include"});
                                const d = await r.json();
                                if (d && d.Code === 0 && d.Data && window.decrypt) {
                                    const u = String(window.decrypt(d.Data) || "");
                                    if (/^https?:/.test(u) && u.indexOf(".m3u8") >= 0) return u;
                                }
                            } catch (e) {}
                        }
                        return "";
                    }""",
                    vid,
                ) or ""
            except Exception:
                full_url = ""
            # 页面可能自行播放，顺带从 <video>/资源里兜底（不进 preview 分支）
            if not full_url:
                try:
                    full_url = page.evaluate(
                        """() => {
                            const v = document.querySelector("video");
                            const s = v ? (v.currentSrc || v.src || "") : "";
                            return (s.indexOf("http") === 0 && s.indexOf(".m3u8") >= 0) ? s : "";
                        }"""
                    ) or ""
                except Exception:
                    full_url = ""

        if not full_url:
            try:
                s = page.evaluate("() => window.makepreviewquery('" + vid + "')")
                if s:
                    m3u8_url = f"https://www.bestv.com.cn/api/source/preview.m3u8?s={s}"
            except Exception as e:
                browser.close()
                return {"ok": False, "error": f"生成播放签名失败：{e}"}

        browser.close()

    title = _fetch_title(vid) or "百视TV"

    if full_url:
        return {
            "ok": True,
            "video_id": vid,
            "title": title,
            "uploader": "",
            "duration": None,
            "thumbnail": "",
            "webpage_url": url,
            "video_url": full_url,
            "ext": "m3u8",
            "is_live": False,
            "full": True,
        }

    if not m3u8_url:
        return {"ok": False, "error": "未能生成百视TV播放地址"}

    # 无登录态：preview.m3u8 只给试看（《上海滩往事》仅 1 个 9s 分片）。
    # 拉取清单统计 EXTINF 总时长，< 60s 判为试看片段，明确提示需要登录 Cookie。
    total = _probe_manifest(m3u8_url)
    if total and total < 60:
        return {
            "ok": False,
            "error": (
                f"百视TV 网页端仅提供试看片段（约 {int(total)} 秒），完整版需登录 Cookie"
                "（网页登录后由 /api/source/video 返回完整流）或在百视TV APP 观看"
            ),
        }

    return {
        "ok": True,
        "video_id": vid,
        "title": title,
        "uploader": "",
        "duration": None,
        "thumbnail": "",
        "webpage_url": url,
        "video_url": m3u8_url,
        "ext": "m3u8",
        "is_live": False,
    }


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    ck = sys.argv[2] if len(sys.argv) > 2 else ""
    print(json.dumps(resolve(u, cookie=ck), ensure_ascii=False, indent=2))
