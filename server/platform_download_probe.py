#!/usr/bin/env python3
"""收录平台「真实下载可用性」巡检（每 3 天一次）。

和 platform_health_check.py 的分工：
  * platform_health_check.py：每 12h 测 **解析**（/api/resolve），证据是样本 + 成功遥测 + 需求榜；
  * 本脚本：每 3 天测 **下载链路**——解析后真的去取媒体流的前一小段字节，
    确认「解析得到链接」之后「链接也真的能拉到数据」。两者互为补充，互不替代。

隐私口径（硬规则，勿回退）：
  1. 候选链接只从用户使用记录 `downloads/tasks_state.json` 的原始 `url` 字段取；
     **绝不读** `play_url` / `audio_play_url` / `source_url`（这些是带签名的取件直链）。
  2. 取到后立刻脱敏：丢掉 userinfo / 端口 / fragment，query 只保留白名单里的
     公开内容 ID（fid/vid/bvid 等），签名、追踪、账号参数全丢。
     唯一例外：小红书 `xsec_token` 是公开笔记的内容分享令牌，不带它解析不出视频；
     它只进「探测链接」，不进落盘/后台展示链接。
  3. 落盘和后台展示的只有脱敏后的链接；错误文本里的 URL 也会被替换成 `[link]`。
  4. 不读任务标题、账号、设备、Cookie，不把用户身份写进报告。
  5. 无使用记录的平台回落公开样本库 platform_samples.json（同样脱敏）；
     两边都没有就记 `no_link`，**不臆造链接**。

判定：
  ok       至少一个链接成功拉到媒体字节
  broken   有链接、解析/拉流全失败，且不像内容级限制 ⇒ 需要修平台链路
  blocked  失败但像会员/登录/地区/内容失效 ⇒ 不是平台整体坏了，后台仍可见
  no_link  没有可用测试链接 ⇒ 等真实用户使用记录积累，不算故障
  error    巡检脚本自身异常

用法：
    python platform_download_probe.py
    python platform_download_probe.py --only bilibili douyin --dry-run
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

PROBE_INTERVAL_DAYS = 3
LINKS_PER_PLATFORM = 2
# 本机解析 worker（Playwright）同一时刻只接一个任务；并发会把别人/自己挤成
# 「解析服务正忙」⇒ 假失败。巡检本来就每 3 天一次，宁可慢也要准。
DEFAULT_WORKERS = 1
DEFAULT_TIMEOUT = 45
MAX_PROBE_BYTES = 64 * 1024
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

_HERE = Path(__file__).resolve().parent


def _repo_root() -> Path:
    """本地脚本在 server/，线上脚本直接放 /opt/vdl-worker/；两处都能定位到仓库根。"""
    for cand in (_HERE.parent, _HERE):
        if (cand / "web" / "admin" / "index.html").exists():
            return cand
    return _HERE.parent


ROOT = _repo_root()
DATA_DIR = Path(os.environ.get("VDL_DOWNLOAD_PROBE_DATA") or (ROOT / "data"))
OUT_PATH = DATA_DIR / "platform_download_probe.json"
HISTORY_PATH = DATA_DIR / "platform_download_probe_history.jsonl"
TASKS_PATH = Path(os.environ.get("VDL_DOWNLOAD_PROBE_TASKS") or (ROOT / "downloads" / "tasks_state.json"))
SAMPLES_PATH = Path(os.environ.get("VDL_DOWNLOAD_PROBE_SAMPLES") or (_HERE / "platform_samples.json"))

# 内容级 / 账号级限制：平台本身通常没坏，单独标 blocked，不触发误修。
# 有些平台（微博 fid / 央视频 vid）把公开内容 ID 放在 query 里，全删会把链接
# 洗成不可测的页面根路径 ⇒ 误报平台坏。这里只放行「内容定位」白名单，
# 其余一律丢弃：token/sign/signature/code、spm/utm、uid/openid/user 等。
_SAFE_QUERY_KEYS = frozenset({
    "id", "vid", "fid", "v", "bvid", "aid", "cid", "tid", "pid",
    "p", "page", "list", "playlist", "album", "album_id",
    "video_id", "videoid", "showid", "contentid", "content_id",
    # 央视频的 /video 页必须带 type=0/2 才能进播放页；只放行这三个公开枚举值，
    # 其余 type 值（可能是账号/权限标记）一律丢弃。
    "type",
})
_SAFE_TYPE_VALUES = frozenset({"0", "1", "2"})

# 小红书公开分享链接的 xsec_token 是「内容访问令牌」而非账号 Cookie：
# 去掉它页面会返回「无视频格式」，但保留后能正常拉流。只允许 xiaohongshu.com
# 主域在**探测用链接**里带这一个参数；后台报告/历史仍用不带 token 的展示链接。
_XHS_SHARE_HOSTS = frozenset({"xiaohongshu.com", "www.xiaohongshu.com"})
_XHS_SHARE_QUERY_KEYS = frozenset({"xsec_token"})

# Pomo（pomo.mom）的播放页用 ?plugin=plyr_player&gid=<内容ID> 定位内容，
# 去掉这两个参数只剩首页 ⇒ 解析不出视频。它们都是公开内容定位参数（非账号态），
# 同样只在「探测用链接」保留；后台展示/落盘仍是不带 query 的干净链接。
_POMO_SHARE_HOSTS = frozenset({"pomo.mom", "www.pomo.mom"})
_POMO_QUERY_KEYS = frozenset({"plugin", "gid"})

# ── 强登录态平台的巡检 Cookie（私有文件，绝不进报告/历史/后台）──────────────
# 新片场有字节 WAF：不带有效登录 Cookie 时网页层恒 403，巡检会误报平台坏。
# 这里只给明确列出的 host 读一份私有 Cookie（运维单独落盘、权限 600），
# 仅喂给下载器解析用；Cookie 原文不进 sanitize_url / 落盘 JSON / 错误文本。
# 未配置文件或读失败 ⇒ 返回空串，行为与改动前完全一致（该平台照旧判 blocked）。
_PRIVATE_COOKIE_DIR = Path(os.environ.get("VDL_PROBE_COOKIE_DIR") or "/opt/vdl-worker/.private")
_COOKIE_HOSTS: dict[str, str] = {
    # host 后缀 → 私有文件名（文件内存的是可直接放进 Cookie 请求头的字符串）
    "xinpianchang.com": "xinpianchang.cookie",
    # 百视TV：网页端游客只有 9s 试看，登录后 /api/source/video 才给正片
    "bestv.com.cn": "bestv.cookie",
}
_cookie_cache: dict[str, str] = {}


def _probe_cookie_for_host(host: str) -> str:
    """只给白名单 host 读私有登录 Cookie；其余平台一律返回空串。

    读取结果做进程内缓存（巡检一轮多链接不重复读盘），失败不抛异常、不记原文。
    """
    host = (host or "").lower().strip()
    filename = ""
    for suffix, fn in _COOKIE_HOSTS.items():
        if host == suffix or host.endswith("." + suffix):
            filename = fn
            break
    if not filename:
        return ""
    if filename in _cookie_cache:
        return _cookie_cache[filename]
    out = ""
    try:
        p = _PRIVATE_COOKIE_DIR / filename
        if p.is_file():
            out = p.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 — Cookie 读取失败不能拖垮巡检
        out = ""
    _cookie_cache[filename] = out
    return out

_BLOCK_MARKERS = (
    "会员", "vip", "付费", "登录", "登陆", "cookie", "地区", "版权", "私密", "私有",
    "不可播放", "已删除", "已下架", "不存在", "失效", "粉丝可见", "年龄限制",
    "not found", "removed", "deleted", "private", "login", "sign in", "geo", "premium",
)


# --------------------------------------------------------------------------- #
# 脱敏与候选链接
# --------------------------------------------------------------------------- #
def sanitize_url(raw: str, *, dns_check: bool = True,
                 keep_xhs_share_token: bool = False) -> str:
    """把用户记录里的原始链接洗成只含 scheme/host/path 的可公开测试链接。

    keep_xhs_share_token=True 仅供「实际探测」使用：小红书 xsec_token 是内容分享令牌，
    去掉后解析不出视频；报告与后台展示一律调用默认参数，不把 token 写进结果。
    返回值空串表示「这条不能用于测试」。纯函数（dns_check=False 时）便于离线守卫。
    """
    s = str(raw or "").strip()
    if not s or len(s) > 2048:
        return ""
    try:
        p = urllib.parse.urlparse(s)
    except Exception:  # noqa: BLE001
        return ""
    scheme = (p.scheme or "").lower()
    if scheme not in ("http", "https") or not p.hostname:
        return ""
    # URL 里可能带 user:pass@ —— 直接洗掉 userinfo，只留公开 host + path。
    # （不因为带凭据就丢掉整条：那往往是老分享链接粘出来的， host/path 仍可用于巡检。）
    host = p.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".local", ".internal")):
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        # IP 直链可能是内网/云元数据/本机服务，不拿来做平台巡检
        return ""
    if p.port and p.port not in (80, 443):
        return ""
    if p.port == 80 and scheme != "http" or p.port == 443 and scheme != "https":
        return ""
    if dns_check:
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror:
            infos = []  # DNS 抖动交给下载器统一报错，不误杀
        if infos:
            public = False
            for info in infos:
                try:
                    addr = ipaddress.ip_address(info[4][0])
                except ValueError:
                    continue
                if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                    addr = addr.ipv4_mapped
                if not (addr.is_private or addr.is_loopback or addr.is_link_local
                        or addr.is_reserved or addr.is_multicast):
                    public = True
                    break
            if not public:
                return ""
    path = re.sub(r"/{2,}", "/", p.path or "").rstrip("/")
    keep: list[tuple[str, str]] = []
    extra_keys = frozenset()
    if keep_xhs_share_token:
        if host in _XHS_SHARE_HOSTS:
            extra_keys = _XHS_SHARE_QUERY_KEYS
        elif host in _POMO_SHARE_HOSTS:
            extra_keys = _POMO_QUERY_KEYS
    try:
        for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=False):
            key = k.lower()
            allowed = key in _SAFE_QUERY_KEYS or key in extra_keys
            if allowed and len(v) <= 160:
                # type 只在央视频公开枚举里放行，避免把权限/账号标记带进报告
                if key == "type" and v not in _SAFE_TYPE_VALUES:
                    continue
                keep.append((k, v))
    except Exception:  # noqa: BLE001 - 畸形 query 直接全丢
        keep = []
    query = urllib.parse.urlencode(keep[:4])
    return urllib.parse.urlunparse((scheme, host, path, "", query, ""))


def _platforms_module():
    # 延迟导入：脱敏守卫测试不需要 yt-dlp
    return _import_module("platforms")


def platform_of(url: str) -> tuple[str, str]:
    """返回 (key, name)；不支持/异常返回 ('', '')。"""
    try:
        _, p = _platforms_module().parse_source(url)
        return str(p.key), str(p.name)
    except Exception:  # noqa: BLE001
        return "", ""


def load_usage_candidates(path: Path, per_platform: int = LINKS_PER_PLATFORM) -> dict[str, list[dict]]:
    """只从 tasks_state.json 的 `url` 取候选；优先级：completed > 其它，近的在前。"""
    out: dict[str, list[dict]] = {}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return out
    tasks = d.get("tasks") if isinstance(d, dict) else None
    if not isinstance(tasks, list):
        return out

    def _rank(t: dict) -> tuple[int, float]:
        status = str(t.get("status") or "")
        try:
            created = float(t.get("created_at") or 0)
        except (TypeError, ValueError):
            created = 0.0
        return (0 if status == "completed" else 1, -created)

    for t in sorted((x for x in tasks if isinstance(x, dict)), key=_rank):
        # 🔴 只读原始输入 url；play_url / audio_play_url / source_url 是签名直链，绝不碰。
        clean = sanitize_url(t.get("url"))
        if not clean:
            continue
        # 探测链接可以带「小红书内容分享令牌」；报告链接始终是上面的脱敏版。
        probe_url = sanitize_url(t.get("url"), keep_xhs_share_token=True) or clean
        key, name = platform_of(clean)
        if not key or len(out.get(key, [])) >= per_platform:
            continue
        out.setdefault(key, []).append(
            {"url": clean, "probe_url": probe_url, "name": name, "source": "usage"})
    return out


def load_sample_candidates(path: Path, per_platform: int = LINKS_PER_PLATFORM) -> dict[str, list[dict]]:
    """公开样本库兜底：没有真实使用记录的平台也能覆盖，不会臆造链接。"""
    out: dict[str, list[dict]] = {}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return out
    for key, cfg in d.items():
        if key.startswith("_") or not isinstance(cfg, dict):
            continue
        for raw in cfg.get("urls") or []:
            clean = sanitize_url(raw)
            if not clean:
                continue
            probe_url = sanitize_url(raw, keep_xhs_share_token=True) or clean
            _, name = platform_of(clean)
            if not name:
                name = str(cfg.get("name") or key)
            if len(out.get(key, [])) >= per_platform:
                break
            out.setdefault(key, []).append(
                {"url": clean, "probe_url": probe_url, "name": name, "source": "sample"})
    return out


# --------------------------------------------------------------------------- #
# 真实下载探测
# --------------------------------------------------------------------------- #
_IMPORT_LOCK = threading.Lock()


def _import_module(name: str):
    """线上脚本在仓库根、本地在 server/；两处的模块路径都补齐。

    🔴 必须加锁：ThreadPoolExecutor 多个线程同时首次 import downloader 时，
    后来的线程会从 sys.modules 拿到「尚未执行完」的半初始化模块，
    报 `partially initialized module ... has no attribute 'probe'`，
    把脚本自身 bug 误报成 16 个平台全坏。
    """
    with _IMPORT_LOCK:
        for cand in (_HERE, _HERE / "server", _HERE.parent):
            if (cand / (name + ".py")).is_file() and str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
        import importlib
        return importlib.import_module(name)


def _safe_error(exc: BaseException | str, limit: int = 240) -> str:
    s = re.sub(r"https?://\S+", "[link]", str(exc or ""))
    s = re.sub(r"[\r\n\t]+", " ", s).strip()
    return s[:limit] or "未知错误"


def _pick_media_target(info: dict) -> dict | None:
    """从 probe() 结果里挑一条最短路径的媒体地址，不下载整片。"""
    fmts = info.get("requested_formats") or []
    if not fmts:
        fmts = [f for f in (info.get("formats") or []) if isinstance(f, dict) and f.get("url")]
    if fmts:
        return fmts[0]
    if info.get("url"):
        return info
    return None


def _fetch_bytes(url: str, headers: dict, proxy: str, timeout: int, max_bytes: int) -> tuple[bool, str]:
    """Range 拉前 N 字节；m3u8 会跟到第一个分片再拉，确认真的有数据。"""
    hs = {"User-Agent": UA}
    for k, v in (headers or {}).items():
        if str(k).lower() in ("user-agent", "referer", "origin", "accept", "range"):
            hs[str(k)] = str(v)
    hs["Range"] = "bytes=0-%d" % (max_bytes - 1)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))

    def _get(u: str, extra: dict | None = None, depth: int = 0) -> tuple[bool, str]:
        h = dict(hs)
        h.update(extra or {})
        req = urllib.request.Request(u, headers=h)
        with opener.open(req, timeout=timeout) as r:
            status = int(getattr(r, "status", 200))
            if status not in (200, 206):
                return False, "HTTP %d" % status
            body = r.read(max_bytes)
            ctype = (r.headers.get("Content-Type") or "").lower()
            # 🔴 最终 URL（跟随重定向后的地址）才是 m3u8 相对分片的正确 base：
            # 如 pomo 的 index.m3u8 会 302 到 svip17.dibgrt.com，分片 /redirect/...
            # 必须拼在跳转后的域名上；用原始 u 拼会拼回旧域名 ⇒ 404 假失败。
            final_url = r.geturl() or u
        if not body:
            return False, "HTTP %d 但返回 0 字节" % status
        is_list = "mpegurl" in ctype or urllib.parse.urlparse(u).path.lower().endswith(".m3u8")
        if is_list and depth < 3:
            lines = [x.strip() for x in body.decode("utf-8", "ignore").splitlines()]
            variants = [x for x in lines if x and not x.startswith("#")]
            if not variants:
                return False, "m3u8 里没有可下载分片"
            nxt = urllib.parse.urljoin(final_url, variants[0])
            # 分片请求不需要继承主播放列表的 Range（分段本身可能很小）
            nxt_headers = dict(hs)
            nxt_headers.pop("Range", None)
            return _get(nxt, nxt_headers, depth + 1)
        return True, "HTTP %d · %d bytes" % (status, len(body))

    try:
        # 部分平台（如乐视）把 m3u8 内联成 data:application/vnd.apple.mpegurl;base64,...
        # 直接喂给 urlopen 会 int() 报错。解码后走同一套「跟到第一个分片」逻辑。
        if str(url).lower().startswith("data:"):
            import base64
            head, _, payload = str(url).partition(",")
            if ";base64" in head.lower():
                body = base64.b64decode(payload)
            else:
                body = urllib.parse.unquote_to_bytes(payload)
            text = body.decode("utf-8", "ignore")
            lines = [x.strip() for x in text.splitlines()]
            variants = [x for x in lines if x and not x.startswith("#")]
            if not variants:
                return False, "data URI m3u8 里没有可下载分片"
            # 内联 m3u8 的分片通常仍是绝对 URL；相对则沿用原视频页 host 无法解析，
            # 交给 _get 按绝对 URL 处理（Relative 会由 urljoin 以空 base 保留）。
            return _get(variants[0], {k: v for k, v in hs.items() if k != "Range"}, 1)
        return _get(url)
    except urllib.error.HTTPError as e:
        return False, "HTTP %d" % int(e.code)
    except Exception as e:  # noqa: BLE001
        return False, _safe_error(e)


def _probe_once(url: str, timeout: int) -> tuple[bool, str]:
    try:
        downloader = _import_module("downloader")  # 线上 venv 已具备 yt-dlp
        page_host = urllib.parse.urlparse(url).hostname or ""
        # 仅强登录态平台读私有 Cookie；原文既不落盘也不进错误文本。
        cookie = _probe_cookie_for_host(page_host)
        info = downloader.probe(url, cookie, "")
        target = _pick_media_target(info)
        if not target:
            return False, "no_media_url：解析成功但没有可拉取的媒体地址"
        media_url = str(target.get("url") or "")
        host = urllib.parse.urlparse(media_url).hostname or urllib.parse.urlparse(url).hostname or ""
        proxy = downloader._resolve_proxy(host) if host else ""
        ok, detail = _fetch_bytes(
            media_url, target.get("http_headers") or info.get("http_headers") or {},
            proxy, timeout, MAX_PROBE_BYTES)
        return ok, detail
    except Exception as e:  # noqa: BLE001
        # LinkError/ResolveError 的 hint 才是可行动原因（如「需登录 Cookie」），
        # 只取 str(exc) 会只剩「视频解析失败」，后台看不出该修什么。
        detail = _safe_error(e)
        hint = _safe_error(getattr(e, "hint", ""), 160)
        cat = str(getattr(e, "category", "") or "")
        if hint and hint not in detail:
            detail += " · " + hint
        if cat:
            detail += " [%s]" % cat[:24]
        return False, detail


def probe_link(url: str, timeout: int = DEFAULT_TIMEOUT) -> tuple[bool, str]:
    """解析 + 拉流；可恢复的瞬态失败等 6 秒重试一次，避免误报成平台故障/限制。

    2026-12-19 补入新片场字节 WAF 挑战（`风控校验未通过`）：实测连续两次采样
    10 次有 2 次命中挑战，下一轮即恢复；不重试会被 `classify_failure` 归成
    `blocked`，后台据此显示「内容级限制」是错的。口径与「解析服务正忙」一致，
    只对明确可恢复的两类文本重试，不掩盖真实 Cookie 过期/会员限制。
    """
    retryable = ("解析服务正忙", "风控校验未通过")
    for attempt in range(2):
        ok, detail = _probe_once(url, timeout)
        if ok or not any(m in detail for m in retryable):
            return ok, detail
        if attempt == 0:
            time.sleep(6)
    return False, detail


def classify_failure(detail: str) -> str:
    low = (detail or "").lower()
    if "no_media_url" in low:
        return "no_media_url"
    if "解析服务正忙" in detail:
        return "busy"
    if "timeout" in low or "timed out" in low:
        return "timeout"
    if any(m in low for m in _BLOCK_MARKERS):
        return "blocked"
    return "broken"


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def run_once(*, links: int = LINKS_PER_PLATFORM, workers: int = DEFAULT_WORKERS,
             timeout: int = DEFAULT_TIMEOUT, only: set[str] | None = None,
             dry_run: bool = False, tasks_path: Path = TASKS_PATH,
             samples_path: Path = SAMPLES_PATH, data_dir: Path = DATA_DIR) -> dict:
    plats = _platforms_module()
    catalog = [p for p in plats.platform_catalog()
               if p["key"] not in plats.DISABLED_PLATFORMS]
    if only:
        catalog = [p for p in catalog if p["key"] in only]

    usage = load_usage_candidates(tasks_path, links)
    samples = load_sample_candidates(samples_path, links)
    jobs: list[tuple[str, dict]] = []
    for p in catalog:
        key = p["key"]
        seen: set[str] = set()
        for cand in usage.get(key, []) + samples.get(key, []):
            if cand["url"] in seen or len([j for j in jobs if j[0] == key]) >= links:
                continue
            seen.add(cand["url"])
            jobs.append((key, cand))

    results: dict[str, list[dict]] = {p["key"]: [] for p in catalog}
    if not dry_run:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            # 实测用 probe_url（小红书需要内容分享令牌），展示用 c["url"]（已脱敏）。
            futures = {pool.submit(probe_link, c.get("probe_url") or c["url"], timeout): (key, c)
                       for key, c in jobs}
            for fut in as_completed(futures):
                key, cand = futures[fut]
                try:
                    ok, detail = fut.result()
                except Exception as e:  # noqa: BLE001
                    ok, detail = False, _safe_error(e)
                results.setdefault(key, []).append(
                    {"url": cand["url"], "source": cand["source"],
                     "ok": bool(ok), "detail": _safe_error(detail),
                     "reason": "" if ok else classify_failure(detail)})
    else:
        for key, cand in jobs:
            results.setdefault(key, []).append(
                {"url": cand["url"], "source": cand["source"], "ok": False,
                 "detail": "dry-run 未实际下载", "reason": "dry_run"})

    items = []
    for p in catalog:
        key, name = p["key"], p["name"]
        attempts = results.get(key, [])
        passed = [a for a in attempts if a["ok"]]
        failed = [a for a in attempts if not a["ok"]]
        if not attempts:
            status, reason = "no_link", "没有可用的非敏感测试链接（等用户使用记录或补公开样本）"
        elif passed:
            status, reason = "ok", ""
        elif all(a.get("reason") == "blocked" for a in failed):
            status, reason = "blocked", "内容级限制（会员/登录/地区/内容失效），非平台整体故障"
        elif all(a.get("reason") in ("busy", "dry_run") for a in failed):
            status, reason = "busy", "解析服务正忙（已重试），下一轮再测；不算平台故障"
        else:
            status = "broken"
            reason = next((a["detail"] for a in failed
                           if a.get("reason") not in ("blocked", "dry_run")),
                          failed[0]["detail"] if failed else "")
        items.append({
            "key": key, "name": name, "status": status,
            # 正常平台没有失败原因；别把空串喂给 _safe_error 变成「未知错误」
            "reason": _safe_error(reason) if reason else "",
            "checked": len(attempts), "passed": len(passed), "failed": len(failed),
            "sources": sorted({a["source"] for a in attempts}),
            "links": [a["url"] for a in attempts],  # 已脱敏，只有 scheme/host/path
            "errors": [_safe_error(a["detail"]) for a in failed[:3]],
        })
    order = {"broken": 0, "blocked": 1, "busy": 2, "no_link": 3, "ok": 4}
    items.sort(key=lambda x: (order.get(x["status"], 9), x["name"]))
    counts: dict[str, int] = {}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    report = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "interval_days": PROBE_INTERVAL_DAYS,
        "links_per_platform": links,
        "dry_run": bool(dry_run),
        "summary": {
            "total": len(items), "counts": counts,
            "need_attention": counts.get("broken", 0) + counts.get("blocked", 0),
        },
        "privacy": "仅用使用记录中的原始页面链接，筛掉签名/追踪/账号参数，只留白名单内容ID（小红书 xsec_token 仅用于实测、不写入报告链接）；不读播放直链与 Cookie",
        "platforms": items,
    }

    if not dry_run:
        data_dir.mkdir(parents=True, exist_ok=True)
        tmp = OUT_PATH.with_suffix(".json.tmp") if data_dir == DATA_DIR else data_dir / "platform_download_probe.json.tmp"
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(data_dir / "platform_download_probe.json")
        hist = {"generated_at": report["generated_at"], "summary": report["summary"],
                "failures": [{"key": i["key"], "name": i["name"], "status": i["status"],
                              "reason": i["reason"]} for i in items if i["status"] != "ok"]}
        with (data_dir / "platform_download_probe_history.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(hist, ensure_ascii=False) + "\n")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="收录平台真实下载可用性巡检（每 3 天）")
    ap.add_argument("--links", type=int, default=LINKS_PER_PLATFORM, help="每平台最多测几条链接")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="并发数")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="单次拉流超时（秒）")
    ap.add_argument("--only", nargs="*", default=None, help="只测指定平台 key")
    ap.add_argument("--dry-run", action="store_true", help="只列候选链接，不实际下载")
    args = ap.parse_args()
    report = run_once(links=max(1, min(args.links, 5)), workers=max(1, min(args.workers, 8)),
                      timeout=max(5, min(args.timeout, 180)),
                      only=set(args.only) if args.only else None, dry_run=args.dry_run)
    s = report["summary"]
    print("[下载巡检] %s · 平台 %d · 正常 %d · 需修 %d · 受限 %d · 无链接 %d" % (
        report["generated_at"], s["total"], s["counts"].get("ok", 0),
        s["counts"].get("broken", 0), s["counts"].get("blocked", 0),
        s["counts"].get("no_link", 0)))
    for it in report["platforms"]:
        if it["status"] in ("broken", "blocked"):
            print("  ⚠️ %s(%s): %s — %s" % (it["name"], it["key"], it["status"], it["reason"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
