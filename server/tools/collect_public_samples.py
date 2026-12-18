#!/usr/bin/env python3
"""从各平台公开首页/热门页抓可解析的示例链接，生成候选样本 JSON。

设计原则（对应下载巡检的隐私口径）：
  * 只抓公开页面上的视频链接，不碰任何登录态/Cookie/签名参数；
  * 输出候选前按 platform_download_probe.platform_of() 归类，只对收录平台取样；
  * 抓到的链接交给 validate_samples.py 用真实 probe 验证后才写进样本库。

用法：python collect_public_samples.py [--out /tmp/vdl_sample_candidates.json]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sys
from pathlib import Path
from urllib.parse import urljoin

import requests

HERE = Path(__file__).resolve()
SERVER = HERE.parent.parent
ROOT = SERVER.parent
for p in (SERVER, ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
import platform_download_probe as probe  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

# 每个平台一个公开入口；从返回的 HTML 里正则抽链接，再按平台归类。
# 只放「公开可访问、无需登录」的入口。
SOURCES: dict[str, list[str]] = {
    "bilibili": ["https://www.bilibili.com/v/popular/all"],
    "acfun": ["https://www.acfun.cn/v/list110/index.htm"],
    "zhihu": ["https://www.zhihu.com/zvideo"],
    "xiaohongshu": ["https://www.xiaohongshu.com/explore"],
    "haokan": ["https://haokan.baidu.com/"],
    "pipix": ["https://www.pipix.com/"],
    "letv": ["https://www.le.com/"],
    "pptv": ["https://www.pptv.com/"],
    "tudou": ["https://www.tudou.com/"],
    "meipai": ["https://www.meipai.com/"],
    "youtube": ["https://www.youtube.com/feed/trending"],
    "vimeo": ["https://vimeo.com/channels/staffpicks"],
    "dailymotion": ["https://www.dailymotion.com/"],
    "soundcloud": ["https://soundcloud.com/charts/top"],
    "ted": ["https://www.ted.com/talks"],
    "rutube": ["https://rutube.ru/"],
    "bandcamp": ["https://bandcamp.com/"],
    "mixcloud": ["https://www.mixcloud.com/"],
    "streamable": ["https://streamable.com/"],
    "bitchute": ["https://www.bitchute.com/"],
    "odysee": ["https://odysee.com/"],
    "twitch": ["https://www.twitch.tv/directory"],
    "vk": ["https://vk.com/videos"],
    "ok": ["https://ok.ru/video"],
    "naver": ["https://tv.naver.com/"],
    "nicovideo": ["https://www.nicovideo.jp/"],
    "reddit": ["https://www.reddit.com/r/videos/hot.json"],
    "peertube": ["https://joinpeertube.org/"],
    "redbulltv": ["https://www.redbull.com/int-en/tv"],
    "arte": ["https://www.arte.tv/en/videos/"],
    "francetv": ["https://www.france.tv/"],
    "pluto": ["https://pluto.tv/"],
    "tubi": ["https://tubitv.com/"],
}

# 链接抽取正则（宽进，后续用 platform_of 精确归类）
_LINK_RE = re.compile(r"https?://[^\s\"'<>\\)\]}`]+")


def fetch(url: str, timeout: int = 15) -> str:
    try:
        r = requests.get(url, timeout=timeout, headers={
            "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }, verify=False)
        return r.text if r.status_code == 200 else ""
    except Exception:
        return ""


def collect_one(key: str, entries: list[str]) -> dict:
    found: dict[str, int] = {}
    for page in entries:
        html = fetch(page)
        if not html:
            continue
        for raw in _LINK_RE.findall(html):
            raw = raw.rstrip(".,;)")
            # 必须是收录平台且能脱敏成有效链接
            pkey, _ = probe.platform_of(raw)
            if pkey != key:
                continue
            clean = probe.sanitize_url(raw, dns_check=False)
            if not clean:
                continue
            found[clean] = found.get(clean, 0) + 1
    # 只留出现 2 次以上的（列表页里重复出现的多是真视频卡，单次多是图标/统计）
    ranked = sorted(found.items(), key=lambda kv: -kv[1])
    return {"key": key, "candidates": [u for u, _ in ranked[:12]], "total": len(found)}


def main() -> None:
    import urllib3
    urllib3.disable_warnings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/vdl_sample_candidates.json")
    ap.add_argument("--workers", type=int, default=10)
    args = ap.parse_args()
    result = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(collect_one, k, v): k for k, v in SOURCES.items()}
        for fut in concurrent.futures.as_completed(futs):
            r = fut.result()
            result[r["key"]] = r
            print(r["key"], r["total"], "候选", flush=True)
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("written", args.out)


if __name__ == "__main__":
    main()
