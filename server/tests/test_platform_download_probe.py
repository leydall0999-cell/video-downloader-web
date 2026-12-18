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
