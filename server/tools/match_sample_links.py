#!/usr/bin/env python3
"""盘点无样本平台，并把它们与 yt-dlp 官方测试链接按域名匹配。

只输出匹配结果，不修改任何文件；供人工/后续脚本挑选公开测试样本。
"""
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from yt_dlp.extractor import gen_extractor_classes

HERE = Path(__file__).resolve()
SERVER = HERE.parent.parent
sys.path.insert(0, str(SERVER))
import platforms  # noqa: E402


def main() -> None:
    tests = []
    for cls in gen_extractor_classes():
        t = getattr(cls, "_TEST", None) or {}
        u = t.get("url") if isinstance(t, dict) else None
        if u and isinstance(u, str):
            tests.append((cls.__name__, u))

    samples_path = SERVER / "platform_samples.json"
    samples = json.loads(samples_path.read_text(encoding="utf-8")) if samples_path.exists() else {}
    # platform_catalog() 只给 front-end 的 key/name/icon（无 domains），
    # 用 SUPPORTED_PLATFORMS 才能拿到域名做匹配；同时排除已下线平台。
    cat = [p for p in platforms.SUPPORTED_PLATFORMS
           if p.key not in getattr(platforms, "DISABLED_PLATFORMS", ())]

    def field(p, name):
        return p[name] if isinstance(p, dict) else getattr(p, name)

    missing = [p for p in cat
               if field(p, "key") not in samples
               or not (samples[field(p, "key")].get("urls") or [])]
    print("missing", len(missing), "tests", len(tests))
    hit, miss = {}, []
    for p in missing:
        key, name = field(p, "key"), field(p, "name")
        doms = tuple(field(p, "domains"))
        cand = []
        for cls, u in tests:
            h = (urlparse(u).hostname or "").lower()
            if h and any(h == d or h.endswith("." + d) for d in doms):
                cand.append((cls, u))
        if cand:
            hit[key] = (name, cand[:6])
        else:
            miss.append((key, name, doms))
    print("HIT", len(hit), "MISS", len(miss))
    for k, (n, c) in hit.items():
        print("HIT", k, n, "|", c[0][0], "|", c[0][1][:110])
    print("=== MISS ===")
    for k, n, d in miss:
        print("MISS", k, n, ",".join(d[:3]))


if __name__ == "__main__":
    main()
