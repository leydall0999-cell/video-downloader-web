#!/usr/bin/env python3
"""验证候选样本链接能否被 downloader.probe() 真正解析出媒体地址。

输入：JSON dict {platform_key: [url, ...]} 或 {key: {"candidates": [...]}}
输出：{key: [ok_url, ...]} 写到 --out；同时打印逐条结果。
只有 probe 成功且 formats 非空才算通过 —— 与下载巡检口径一致。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
SERVER = HERE.parent.parent
ROOT = SERVER.parent
for p in (SERVER, ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import downloader  # noqa: E402
import platform_download_probe as probe  # noqa: E402


# 明显不是单个视频/音频播放页的链接：图标、接口、脚本、静态资源。
_NON_VIDEO = re.compile(
    r"\.(png|jpe?g|gif|ico|svg|webp|css|js|json|xml|txt)(\?|$)|"
    r"/api/|/graphql|/feeds?/|/static/|signin|/about|/agreement|/complaint",
    re.I,
)


def check(key: str, url: str) -> tuple[str, str, bool]:
    # 用下载巡检的同款探针：解析 + 实际拉流 64KB。
    # 只看 probe() 会把图标/API/导航页误判成「可解析」（它们也有 url 字段）。
    if _NON_VIDEO.search(url):
        return key, url, False
    try:
        ok, _detail = probe.probe_link(url)
        return key, url, bool(ok)
    except Exception:  # noqa: BLE001
        return key, url, False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", default="/tmp/vdl_sample_valid.json")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--per-platform", type=int, default=2)
    args = ap.parse_args()

    raw = json.loads(Path(args.inp).read_text(encoding="utf-8"))
    tasks: list[tuple[str, str]] = []
    for key, val in raw.items():
        urls = val.get("candidates", []) if isinstance(val, dict) else val
        for u in urls[:8]:
            # 小红书 xsec_token 是内容分享令牌，实测必须保留；巡检报告仍会脱敏展示。
            clean = probe.sanitize_url(u, dns_check=False, keep_xhs_share_token=True)
            if clean:
                tasks.append((key, clean))
    print("tasks", len(tasks), flush=True)

    ok_map: dict[str, list[str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(check, k, u) for k, u in tasks]
        for fut in concurrent.futures.as_completed(futs):
            key, url, ok = fut.result()
            print(("OK  " if ok else "FAIL"), key, url[:90], flush=True)
            if ok and len(ok_map.get(key, [])) < args.per_platform:
                ok_map.setdefault(key, []).append(url)

    Path(args.out).write_text(json.dumps(ok_map, ensure_ascii=False, indent=2), encoding="utf-8")
    print("written", args.out, "platforms", len(ok_map))


if __name__ == "__main__":
    main()
