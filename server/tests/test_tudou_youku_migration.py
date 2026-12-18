"""土豆 → 优酷同 ID 迁移 + 优酷统一分发（离线守卫，不联网）。

背景（2026-12-18）：
  - 土豆主站停运后旧链接 `play.tudou.com/v_show/id_X....html` 302 已失效；
  - 但土豆/优酷共用视频 ID，同 ID 在 `v.youku.com/v_show/id_<id>.html` 仍有页；
  - 优酷 UPC 需 ckey；服务端云 IP 还被风控（云上页面 1KB 反爬页，真因 cloud_ip_bl），
    所以服务端只能如实报 need_ckey（见 platform_samples 的 known_limit）；
  - 桌面端由本机浏览器抓流兜底（app 仓 browser_resolve），故土豆链接在桌面端可下。
"""
import sys
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import downloader as D  # noqa: E402


TUDOU = "https://play.tudou.com/v_show/id_XNjQwNjQ3MDUwNA==.html"
YOUKU = "https://v.youku.com/v_show/id_XNjQwNjQ3MDUwNA==.html"


def test_tudou_id_maps_to_youku_show_page():
    assert D._tudou_youku_url(TUDOU) == YOUKU
    # 移动端 / 其它路径形态同样按 id_ 提取
    assert D._tudou_youku_url("https://m.tudou.com/v/id_XNjQwNjQ3MDUwNA==.html") == YOUKU
    assert D._tudou_youku_url("https://play.tudou.com/") == ""


def test_tudou_falls_back_to_youku_when_302_dead(monkeypatch):
    calls = []

    def _dead(*a, **k):
        raise RuntimeError("302 已失效")

    def _spy(url, cookie="", proxy=""):
        calls.append(url)
        return {"url": "https://cdn/ok.m3u8", "extractor": "stub"}

    monkeypatch.setattr(D, "_expand_generic_302", _dead)
    monkeypatch.setattr(D, "_youku_dispatch", _spy)
    r = D._tudou_info(TUDOU)
    assert calls == [YOUKU]
    assert r["extractor"] == "stub"


def test_tudou_without_id_still_reports_discontinued(monkeypatch):
    monkeypatch.setattr(D, "_expand_generic_302",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dead")))
    try:
        D._tudou_info("https://play.tudou.com/")
        assert False, "应抛 ResolveError"
    except D.ResolveError as e:
        assert getattr(e, "category", "") == "service_discontinued"
