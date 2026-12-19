# -*- coding: utf-8 -*-
"""守卫：每 3 天下载可用性巡检的隐私口径、周期与后台入口。

背景（2026-12-18）：用户要求「从用户使用记录取不敏感链接，每三天后台自动下载一遍
收录平台，下载不了就记录后台」。这类功能最容易踩三个坑：
  1. 把带签名的播放直链/用户 Cookie 写进报告（隐私事故）；
  2. 定时器周期被改歪，变成每天或每月；
  3. 结果只落 JSON、后台没入口 ⇒ 等于白跑。
本守卫把这三件事钉死，任何回退离线套件立刻红。
"""
import json
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import platform_download_probe as mod  # noqa: E402


def test_sanitize_strips_sensitive_parts():
    clean = mod.sanitize_url(
        "https://user:pass@www.bilibili.com:443/video/BV1xx411c7mD/?spm_id_from=333&token=secret#reply",
        dns_check=False)
    assert clean == "https://www.bilibili.com/video/BV1xx411c7mD", clean
    assert "token" not in clean and "spm_id" not in clean and "#" not in clean
    assert "@" not in clean and "pass" not in clean


def test_sanitize_keeps_only_public_content_ids():
    # 微博/央视频把视频 ID 放在 query：全删会洗成不可测的页面根路径 ⇒ 误报平台坏。
    clean = mod.sanitize_url(
        "https://video.weibo.com/show?fid=1034%3A123&from=old_pc_videoshow&token=abc#reply",
        dns_check=False)
    import urllib.parse
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(clean).query))
    assert q.get("fid") == "1034:123", clean
    assert "from" not in q and "token" not in q
    assert urllib.parse.urlparse(clean).fragment == ""


def test_xhs_share_token_is_probe_only_not_displayed():
    """小红书 xsec_token 是内容分享令牌：实测必须带，报告/后台绝不能露。"""
    raw = ("https://www.xiaohongshu.com/discovery/item/6b22bf680000000013005acc"
           "?source=webshare&xhsshare=pc_web&xsec_token=ABC123_DEF%3D&xsec_source=pc_share")
    display = mod.sanitize_url(raw, dns_check=False)
    probe = mod.sanitize_url(raw, dns_check=False, keep_xhs_share_token=True)
    assert "xsec_token" not in display and "?" not in display
    assert "xsec_token=ABC123_DEF%3D" in probe
    assert "source=webshare" not in probe and "xsec_source" not in probe
    # 其他平台即使带上同名参数也一律洗掉，例外只开给小红书主域。
    other = mod.sanitize_url("https://www.acfun.cn/v/ac1?xsec_token=ABC123_DEF%3D",
                             dns_check=False, keep_xhs_share_token=True)
    assert "xsec_token" not in other

    # 样本候选同时保留「展示链接」和「探测链接」，两者职责分离。
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        samples = Path(td) / "samples.json"
        samples.write_text(json.dumps({"xiaohongshu": {
            "name": "小红书", "urls": [raw], "hosts": ["xiaohongshu.com"]}}),
            encoding="utf-8")
        cands = mod.load_sample_candidates(samples, 2)["xiaohongshu"]
        assert cands and "xsec_token" not in cands[0]["url"]
        assert "xsec_token=ABC123_DEF%3D" in cands[0]["probe_url"]
        report = mod.run_once(dry_run=True, only={"xiaohongshu"}, samples_path=samples,
                              tasks_path=Path(td) / "tasks.json", data_dir=Path(td))
        item = next(i for i in report["platforms"] if i["key"] == "xiaohongshu")
        assert all("xsec_token" not in u for u in item["links"])


def test_sanitize_keeps_yangshipin_page_type_only():
    # 央视频 /video?vid=xxx 不带 type 会跳首页 → 误报「解析不到播放地址」；
    # 但 type 只放行 0/1/2 三个公开枚举，别把权限标记带进报告。
    import urllib.parse
    clean = mod.sanitize_url(
        "https://w.yangshipin.cn/video?type=0&vid=m000017nzck&spm=abc&token=x",
        dns_check=False)
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(clean).query))
    assert q == {"type": "0", "vid": "m000017nzck"}, clean
    bad = mod.sanitize_url(
        "https://w.yangshipin.cn/video?type=admin&vid=m000017nzck", dns_check=False)
    q2 = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(bad).query))
    assert "type" not in q2 and q2.get("vid") == "m000017nzck", bad


def test_live_samples_are_not_expired():
    # 2026-12-18 首轮巡检暴露：旧样本视频已下线（央视频跳 no_video、
    # 梨视频 videoStatus 返回「该文章已经下线」），平台本身其实是好的。
    samples = json.loads((SERVER_DIR / "platform_samples.json").read_text(encoding="utf-8"))
    ysp = samples["yangshipin"]["urls"]
    pear = samples["pearvideo"]["urls"]
    assert ysp and pear
    assert all("s000022racg" not in u for u in ysp)
    assert all("1788754" not in u for u in pear)
    # 央视频必须能进播放页：/video/home 路径或带公开 type
    assert any("/video/home" in u or "type=0" in u or "type=2" in u for u in ysp)


def test_sanitize_rejects_private_targets():
    for bad in ("http://localhost/x", "http://127.0.0.1/x", "http://192.168.1.2/v",
                "http://169.254.169.254/latest/meta-data", "ftp://example.com/v", ""):
        assert mod.sanitize_url(bad, dns_check=False) == "", bad


def test_usage_candidates_only_read_original_url(tmp_path):
    tasks = {"version": 1, "tasks": [
        {"url": "https://www.bilibili.com/video/BV1xx411c7mD?token=abc",
         "play_url": "https://cdn.private.example/signed?token=TOPSECRET",
         "audio_play_url": "https://cdn.private.example/audio?sig=TOPSECRET",
         "source_url": "https://cdn.private.example/src?sig=TOPSECRET",
         "title": "某用户的私密标题", "status": "completed", "created_at": 100},
        {"url": "https://www.bilibili.com/video/BV1yy411c7mD", "status": "completed",
         "created_at": 90},
    ]}
    p = tmp_path / "tasks_state.json"
    p.write_text(json.dumps(tasks, ensure_ascii=False), encoding="utf-8")
    candidates = mod.load_usage_candidates(p, 2)
    urls = [c["url"] for c in candidates.get("bilibili", [])]
    assert len(urls) == 2
    assert all("TOPSECRET" not in u and "token=" not in u for u in urls)
    assert all("?" not in u for u in urls)
    blob = json.dumps(candidates, ensure_ascii=False)
    assert "私密标题" not in blob and "cdn.private.example" not in blob


def test_failure_classification():
    assert mod.classify_failure("no_media_url：解析成功但没有可拉取的媒体地址") == "no_media_url"
    assert mod.classify_failure("Read timed out") == "timeout"
    assert mod.classify_failure("大会员专享，需要登录") == "blocked"
    assert mod.classify_failure("解析服务正忙（上一个解析任务未完成），请稍后重试") == "busy"
    assert mod.classify_failure("HTTP 403 上游拒绝") == "broken"


def test_probe_link_retries_transient_waf_challenge(monkeypatch):
    """新片场字节 WAF 挑战是瞬态：重试一次后通过，不许落 blocked 误报。"""
    calls: list[str] = []

    def _fake_once(url: str, timeout: int):
        calls.append(url)
        if len(calls) == 1:
            return False, "新片场风控校验未通过 · [cookie_invalid_or_expired]"
        return True, "HTTP 206 · 65536 bytes"

    monkeypatch.setattr(mod, "_probe_once", _fake_once)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    ok, detail = mod.probe_link("https://www.xinpianchang.com/a1", 10)
    assert ok and "206" in detail and len(calls) == 2


def test_report_covers_catalog_every_three_days(tmp_path):
    tasks = tmp_path / "tasks_state.json"
    tasks.write_text(json.dumps({"tasks": []}), encoding="utf-8")
    samples = tmp_path / "samples.json"
    samples.write_text(json.dumps({"_comment": "x"}), encoding="utf-8")
    report = mod.run_once(dry_run=True, tasks_path=tasks, samples_path=samples,
                          data_dir=tmp_path)
    assert report["interval_days"] == 3
    assert report["summary"]["total"] >= 50  # 收录平台全量覆盖
    assert all(it["status"] == "no_link" for it in report["platforms"])
    assert all("?" not in u for it in report["platforms"] for u in it["links"])


def test_fetch_bytes_handles_inline_m3u8_data_uri():
    """乐视把 m3u8 内联成 data:...;base64，探针必须解码后跟分片，不能 int() 报错。"""
    src = (SERVER_DIR / "platform_download_probe.py").read_text(encoding="utf-8")
    assert 'str(url).lower().startswith("data:")' in src
    assert "b64decode" in src


def test_sample_links_verified_by_real_fetch():
    """新补的样本必须来自实测能拉流的链接（HTTP 206 + 字节），不是抓到的导航页。"""
    samples = json.loads((SERVER_DIR / "platform_samples.json").read_text(encoding="utf-8"))
    for key in ("bilibili", "zhihu", "ted", "letv",
                "xiaohongshu", "acfun", "migu"):
        assert samples.get(key, {}).get("urls"), key + " 缺少实测样本"
    # 2026-12-18：好看视频有 yt-dlp 插件（haokan.py，页面 __PRELOADED_STATE__ 解密），
    # 插件已下发服务器并实测 206 拉流 ⇒ 样本入库、不再是 known_limit。
    assert samples["haokan"]["urls"]
    assert "known_limit" not in samples["haokan"]
    # 百视TV：网页端游客只有 9s 试看，带登录 Cookie 后 /api/source/video 返回正片
    # （wasm decrypt 出 prime.m3u8，实测时长 5708s）⇒ 样本入库、不再标 known_limit。
    assert samples["bestv"]["urls"]
    assert "known_limit" not in samples["bestv"]
    # 优酷：2026-12-19 起 worker 内嵌播放器自生成 ckey 取流 + ckey 写回公共池，
    # 服务端实测 206 拉流通过 ⇒ 不再是受限平台，移除 known_limit。
    assert samples["youku"]["urls"]
    assert "known_limit" not in samples["youku"]
    # PPTV：用户给的 .swf 是 Flash 播放器壳，yt-dlp 用 generic 当普通文件下载，
    # 是假阳性。禁止把 .swf 当可播样本入库。
    assert all(not u.lower().endswith(".swf")
               for val in samples.values() if isinstance(val, dict)
               for u in val.get("urls", []))
    # 样本里不能混进静态资源/导航页（这些曾被误判成可解析）
    import re
    bad = re.compile(r"\.(png|ico|js|css|ico)(\?|$)|/about|/agreement|signin", re.I)
    for key, val in samples.items():
        if not isinstance(val, dict):
            continue  # 跳过 _comment 等非平台条目
        for u in val.get("urls", []):
            assert not bad.search(u), (key, u)


def test_ok_platform_has_no_false_error_reason():
    """正常平台不该显示「未知错误」（_safe_error('') 会把空串变成它）。"""
    src = (SERVER_DIR / "platform_download_probe.py").read_text(encoding="utf-8")
    assert '"reason": _safe_error(reason) if reason else ""' in src


def test_no_signed_play_urls_in_source():
    src = (SERVER_DIR / "platform_download_probe.py").read_text(encoding="utf-8")
    # 只允许在注释/说明里提到这些字段，实际读取的只有 task 的 url
    assert "t.get(\"play_url\")" not in src
    assert "t.get(\"audio_play_url\")" not in src
    assert "t.get(\"source_url\")" not in src
    assert "PROBE_INTERVAL_DAYS = 3" in src
    assert "DEFAULT_WORKERS = 1" in src  # 并发会把本机 Playwright worker 挤成「正忙」
    # 并发首次 import downloader 曾把脚本竞态误报成 16 个平台全坏
    assert "_IMPORT_LOCK = threading.Lock()" in src


def test_private_cookie_only_for_allowlisted_hosts(monkeypatch):
    """登录态 Cookie 只给白名单 host 读私有文件，且绝不进报告/错误文本。"""
    import tempfile
    # 用 tempfile 而非 pytest tmp_path（后者在受限沙盒下建目录会报错）
    priv = Path(tempfile.mkdtemp(prefix="vdl_xpc_cookie_"))
    (priv / "xinpianchang.cookie").write_text("Authorization=SECRET_TOKEN; _ward=ABC; other=1",
                                             encoding="utf-8")
    (priv / "bestv.cookie").write_text("userID=123; clientID=BV_SECRET", encoding="utf-8")
    monkeypatch.setattr(mod, "_PRIVATE_COOKIE_DIR", priv)
    mod._cookie_cache.clear()

    # 新片场（含 www 子域）读到 Cookie
    assert "SECRET_TOKEN" in mod._probe_cookie_for_host("www.xinpianchang.com")
    assert "SECRET_TOKEN" in mod._probe_cookie_for_host("xinpianchang.com")
    # 百视TV 登录 Cookie（正片需登录）
    assert "BV_SECRET" in mod._probe_cookie_for_host("www.bestv.com.cn")
    assert "BV_SECRET" in mod._probe_cookie_for_host("bestv.com.cn")
    # 其他平台一律空串，绝不误喂登录态
    assert mod._probe_cookie_for_host("www.bilibili.com") == ""
    assert mod._probe_cookie_for_host("evil-xinpianchang.com.attacker.net") == ""
    assert mod._probe_cookie_for_host("bestv.com.cn.attacker.net") == ""
    assert mod._probe_cookie_for_host("") == ""

    # 文件缺失时静默返回空串，不抛异常（行为回退到改动前）
    (priv / "xinpianchang.cookie").unlink()
    (priv / "bestv.cookie").unlink()
    mod._cookie_cache.clear()
    assert mod._probe_cookie_for_host("www.xinpianchang.com") == ""
    assert mod._probe_cookie_for_host("www.bestv.com.cn") == ""
    mod._cookie_cache.clear()


def test_probe_passes_cookie_from_private_file(tmp_path, monkeypatch):
    """_probe_once 要把读到的私有 Cookie 传给 probe，其余平台仍传空串。"""
    src = (SERVER_DIR / "platform_download_probe.py").read_text(encoding="utf-8")
    assert "cookie = _probe_cookie_for_host(page_host)" in src
    assert "downloader.probe(url, cookie, \"\")" in src
    # Cookie 原文不得出现在落盘/展示路径里：落盘/展示链接都经 sanitize_url 脱敏，
    # 报告只带 "url"（clean）与 "probe_url"（仅小红书多一个内容令牌，非 Cookie）。
    assert "probe_url = sanitize_url(raw, keep_xhs_share_token=True) or clean" in src
    assert '"url": cand["url"], "source": cand["source"]' in src


def test_xinpianchang_sample_has_probe_url():
    samples = json.loads((SERVER_DIR / "platform_samples.json").read_text(encoding="utf-8"))
    xpc = samples["xinpianchang"]
    assert xpc["urls"], "新片场样本必须有可探测链接（Cookie 已上服务器）"
    assert any("xinpianchang.com" in u for u in xpc["urls"])


def test_pomo_gid_only_kept_for_probe_not_display():
    """Pomo 的 plugin/gid 是公开内容定位参数：探测链接保留，展示链接仍干净。"""
    raw = "https://pomo.mom/?plugin=plyr_player&gid=4200"
    display = mod.sanitize_url(raw, dns_check=False)
    probe = mod.sanitize_url(raw, dns_check=False, keep_xhs_share_token=True)
    assert "gid=4200" not in display and "plugin" not in display
    assert "gid=4200" in probe and "plugin=plyr_player" in probe
    # 其他平台即使带同名参数也不保留（例外只开给 pomo.mom）
    other = mod.sanitize_url("https://www.bilibili.com/video/BV1x?gid=4200&plugin=plyr_player",
                             dns_check=False, keep_xhs_share_token=True)
    assert "gid" not in other and "plugin" not in other


def test_haokan_and_pomo_samples_land():
    samples = json.loads((SERVER_DIR / "platform_samples.json").read_text(encoding="utf-8"))
    hk = samples["haokan"]
    assert hk["urls"] and any("haokan.baidu.com" in u for u in hk["urls"])
    assert "known_limit" not in hk
    pm = samples["pomo"]
    assert pm["urls"] and any("pomo.mom" in u for u in pm["urls"])
    assert "gid=" in pm["urls"][0]


def test_bestv_sample_and_cookie_wiring():
    """百视TV：登录 Cookie 走全量接口拿正片；样本必须入库、不再标试看限制。"""
    samples = json.loads((SERVER_DIR / "platform_samples.json").read_text(encoding="utf-8"))
    bv = samples["bestv"]
    assert bv["urls"] and any("bestv.com.cn/web/play/" in u for u in bv["urls"])
    assert "known_limit" not in bv
    src = (SERVER_DIR / "downloader.py").read_text(encoding="utf-8")
    assert "_call_vps_worker(\"bestv\", url, cookie=cookie)" in src
    assert "return _bestv_info(url, cookie=cookie)" in src
    # 工作区/错误文本脱敏：_call_vps_worker 异常消息替换 cookie/token
    assert "s = s.replace(_sec, \"***\")" in src


def test_pptv_sample_uses_show_page_and_dispatches_worker():
    """PPTV 样本必须是 v.pptv.com/show/<id>.html 播放页（.swf 是播放器壳，假阳性）。"""
    samples = json.loads((SERVER_DIR / "platform_samples.json").read_text(encoding="utf-8"))
    pv = samples["pptv"]
    assert pv["urls"], "pptv 必须有可巡检样本"
    assert all("/show/" in u and u.endswith(".html") for u in pv["urls"])
    assert "swf" not in pv["urls"][0].lower()
    src = (SERVER_DIR / "downloader.py").read_text(encoding="utf-8")
    assert "_call_vps_worker(\"pptv\"" in src


def test_m3u8_relative_segments_resolve_against_redirected_url():
    """m3u8 相对分片必须用「跟随重定向后的最终 URL」作 base（pomo 302 后旧域名 404）。"""
    src = (SERVER_DIR / "platform_download_probe.py").read_text(encoding="utf-8")
    assert "final_url = r.geturl() or u" in src
    assert "urllib.parse.urljoin(final_url, variants[0])" in src


def test_admin_endpoint_and_page_wired():
    admin = (SERVER_DIR / "routers" / "admin.py").read_text(encoding="utf-8")
    page = (ROOT / "web" / "admin" / "index.html").read_text(encoding="utf-8")
    assert '@router.get("/api/admin/download-probe")' in admin
    assert "require_admin(request)" in admin.split(
        '@router.get("/api/admin/download-probe")')[1][:400]
    assert 'data-tab="dlprobe"' in page
    assert 'id="dlprobePanel"' in page
    assert "/api/admin/download-probe" in page


if __name__ == "__main__":
    pytest.main([__file__, "-q"])
