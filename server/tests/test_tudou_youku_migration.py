"""土豆 → 优酷同 ID 迁移 + 优酷统一分发（离线守卫，不联网）。

背景（2026-12-18）：
  - 土豆主站停运后旧链接 `play.tudou.com/v_show/id_X....html` 302 已失效；
  - 但土豆/优酷共用视频 ID，同 ID 在 `v.youku.com/v_show/id_<id>.html` 仍有页；
  - 优酷 UPS 需 ckey；2026-12-19 起 ECS worker 可经内嵌播放器
    （player.youku.com/embed/<vid>，不经被 cloud_ip_bl 拦的 PC 页）自生成 ckey 并取流，
    同时把 ckey 写回公共池，后续请求直连 UPS 快速通道（见 platform_samples）。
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


class _FakeResp:
    def __init__(self, payload):
        import json
        self._b = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_ups(monkeypatch, payload):
    monkeypatch.setattr(D, "_cn_proxy_url", lambda: "")
    monkeypatch.setattr(D.urllib.request, "urlopen", lambda *a, **k: _FakeResp(payload))


def test_youku_accepts_full_length_stream_when_streams_empty(monkeypatch):
    """免费片 UPS 只回 stream（streams 为空）→ 时长覆盖整片 video.seconds 即可用。"""
    payload = {"data": {"video": {"seconds": 542.13}, "pay": {},
                        "stream": [{"height": 720, "milliseconds_video": 542132,
                                    "m3u8_url": "https://pl-ali.youku.com/playlist/m3u8?x=1"}]}}
    _fake_ups(monkeypatch, payload)
    out = D._youku_ups_ckey("XNTA2NTA0MjA1Mg==", "cna=x", "ckey", "utid")
    assert len(out) == 1 and out[0]["height"] == 720


def test_youku_rejects_short_trial_stream(monkeypatch):
    """stream 里只有试看片段（时长远小于整片）⇒ 不得当正片返回。"""
    payload = {"data": {"video": {"seconds": 1250.72}, "pay": {},
                        "stream": [{"height": 720, "milliseconds_video": 360000,
                                    "m3u8_url": "https://pl-ali.youku.com/playlist/m3u8?x=1"}]}}
    _fake_ups(monkeypatch, payload)
    try:
        D._youku_ups_ckey("XNTA2NTA0MjA1Mg==", "cna=x", "ckey", "utid")
        assert False, "试看流不应被采用"
    except D.ResolveError as e:
        assert getattr(e, "category", "") == "parse_failed"


def test_youku_dispatch_falls_back_to_worker_and_stores_ckey(monkeypatch):
    """缺 ckey 时调 worker 内嵌播放器解析，并把 ckey 写回公共池。"""
    import cookie_pool as CP

    st = {"saved": []}

    def _no_ckey(*a, **k):
        raise D.ResolveError("优酷需要播放签名(ckey)", "无 ckey", category="need_ckey")

    def _worker(platform, url, cookie=""):
        assert platform == "youku"
        return {"ok": True, "title": "测试片", "duration": 542, "video_id": "X1",
                "video_url": "https://cdn.example/ok.mp4?vid=X1",
                "protocol": "https", "ckey": "CKEY_FROM_WORKER",
                "http_headers": {"User-Agent": "UA", "Referer": "https://player.youku.com/"}}

    monkeypatch.setenv("VDL_WORKER_URL", "http://127.0.0.1:18731")
    monkeypatch.setattr(D, "_youku_info", _no_ckey)
    monkeypatch.setattr(D, "_call_vps_worker", _worker)
    monkeypatch.setattr(CP, "get_cookie", lambda *a, **k: "")
    monkeypatch.setattr(CP, "get_ckey", lambda *a, **k: None)
    monkeypatch.setattr(CP, "add_ckey", lambda *a, **k: st["saved"].append((a, k)) or True)

    info = D._youku_dispatch(YOUKU)
    assert info["url"] == "https://cdn.example/ok.mp4?vid=X1"
    assert info["extractor"] == "youku" and info["protocol"] == "https"
    assert st["saved"] and st["saved"][0][0] == ("youku.com", "CKEY_FROM_WORKER")


def test_youku_worker_resolver_registered_and_parses_jsonp():
    """daemon 注册 youku 解析器并透传 Cookie；resolver 能解析 JSONP 形式的 UPS 响应。"""
    daemon = (SERVER.parent / "vps_worker" / "vdl_cookie_daemon.py").read_text(encoding="utf-8")
    assert "from youku_resolve import resolve as youku_resolve" in daemon
    assert '"youku": youku_resolve' in daemon
    assert '"youku") and cookie' in daemon
    rp = SERVER.parent / "vps_worker" / "youku_resolve.py"
    assert rp.exists()
    import importlib.util
    spec = importlib.util.spec_from_file_location("youku_resolve_test", rp)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._vid("https://v.youku.com/v_show/id_XNTA2NTA0MjA1Mg==.html") == "XNTA2NTA0MjA1Mg=="
    assert mod._vid("https://player.youku.com/embed/XNTA2NTA0MjA1Mg==") == "XNTA2NTA0MjA1Mg=="
    d = mod._parse_ups_body('youkuPlayer_call_1({"data":{"video":{"title":"t","seconds":12},'
                            '"stream":[{"height":720,"m3u8_url":"https://x/a.m3u8"}]}})')
    assert d["data"]["video"]["title"] == "t"
    assert mod._stream_from_ups(d) == ["https://x/a.m3u8"]


def test_ckey_utid_roundtrip_and_keep(tmp_path, monkeypatch):
    """ckey 配套 utid 落盘可回读；后续写不带 utid 的 ckey 不丢旧 utid（2026-12-19）。"""
    import cookie_pool as CP
    monkeypatch.setattr(CP, "_POOL_DIR", tmp_path)
    assert CP.add_ckey("youku.com", "140#abc+def/=", source="worker", utid="UT/ID+1")
    assert CP.get_ckey("youku.com") == "140#abc+def/="
    assert CP.get_ckey_utid("youku.com") == "UT/ID+1"
    assert CP.add_ckey("youku.com", "NEW_CKEY", source="contrib")
    assert CP.get_ckey("youku.com") == "NEW_CKEY"
    assert CP.get_ckey_utid("youku.com") == "UT/ID+1"


def test_youku_ups_params_url_encoded(monkeypatch):
    """UPS 查询串里 ckey(含 140# / + / =) 与 utid 必须 URL 编码，否则 # 截断、+ 变空格。"""
    seen = {}

    class _Resp:
        def __init__(self, payload):
            self._b = payload

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _fake_open(req, timeout=20, **kw):
        seen["url"] = req.full_url
        seen["cookie"] = req.get_header("Cookie") or ""
        payload = ('{"data":{"video":{"seconds":100},'
                   '"stream":[{"height":720,"milliseconds_video":100000,'
                   '"m3u8_url":"https://pl.example/a.m3u8"}]}}').encode()
        return _Resp(payload)

    monkeypatch.setattr(D.urllib.request, "urlopen", _fake_open)
    monkeypatch.setattr(D, "_cn_proxy_url", lambda: "")
    out = D._youku_ups_ckey("X1", "cna=abc; P_uid=1", "140#abc+def/=", "UT/ID+1")
    assert out and out[0]["m3u8_url"] == "https://pl.example/a.m3u8"
    u = seen["url"]
    assert "#" not in u
    assert "ckey=140%23abc%2Bdef%2F%3D" in u
    assert "utid=UT%2FID%2B1" in u
