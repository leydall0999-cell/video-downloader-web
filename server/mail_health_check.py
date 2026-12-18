#!/usr/bin/env python3
"""邮箱通道健康巡检（独立轻量脚本，配合 systemd timer 高频运行）。

解决的问题（2026-12-18）：
  QQ/163 发件授权码会被邮箱服务商单方面作废，导致用户点「忘记密码」收不到验证码。
  这类故障此前只能等用户反馈才发现。本脚本每隔一段时间对所有发件账户做一次
  SMTP 登录测试，一旦某个授权码失效，就复用「平台健康」后台现成的告警通道：
    1) 往 data/platform_health_alerts.json 追加一条未读告警 → 管理后台首屏亮红条；
    2) 走 data/notify.json 的 webhook（钉钉/企业微信/Bark）推一条群消息。
  完全独立于 platform_health_check.py，不碰平台巡检、不触发自动修复、不重启服务。

设计要点（勿回退）：
  * 只做「登录测试」，不真的发信 —— 不消耗发件配额、不骚扰用户。
  * 状态持久化在 data/mail_health_state.json：首轮 healthy 静默、首轮 broken 要报
    （专门监控不能因「首轮不报」漏掉真实故障）；healthy→broken 报；broken→healthy
    自动把该邮箱的未读告警标记已读（红条自动消，不用人工点）。
  * 同一邮箱同一故障未读时不重复堆叠；已读后若再次故障会重新报。
  * 所有路径可用环境变量覆盖，便于离线测试隔离（绝不写用户家目录/线上数据）。

用法：
    python mail_health_check.py                 # 真实巡检一次
    VDL_MAIL_DRY=1 python mail_health_check.py  # 只打印结果，不写告警/不推送
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import ssl
import sys
import time
from pathlib import Path
from typing import Any, Callable

_HERE = Path(__file__).resolve().parent
# data 目录推断：优先「脚本同级的 data」（ECS 上脚本在 /opt/vdl-worker/ 根），
# 再退回「上一级/data」（本机源码在 server/ 下时对应仓库根/data）。
# 也可用 VDL_HEALTH_DATA 显式指定，避免不同部署布局算错路径。
def _default_data_dir() -> Path:
    same = _HERE / "data"
    parent = _HERE.parent / "data"
    if same.is_dir():
        return same
    if parent.is_dir():
        return parent
    return same


DATA_DIR = Path(os.environ.get("VDL_HEALTH_DATA") or str(_default_data_dir()))
SMTP_CFG_PATH = Path(os.environ.get(
    "VDL_SMTP_CONFIG", str(Path.home() / ".video-downloader" / "smtp.json")))
ALERT_PATH = Path(os.environ.get(
    "VDL_HEALTH_ALERT_OUT", str(DATA_DIR / "platform_health_alerts.json")))
NOTIFY_PATH = Path(os.environ.get(
    "VDL_HEALTH_NOTIFY_CONFIG", str(DATA_DIR / "notify.json")))
STATE_PATH = Path(os.environ.get(
    "VDL_MAIL_STATE", str(DATA_DIR / "mail_health_state.json")))
def is_dry() -> bool:
    """动态读取（不缓存）——便于测试/运行中切换，避免模块加载时读死。"""
    return os.environ.get("VDL_MAIL_DRY", "").strip().lower() in ("1", "true", "yes", "on")


def load_accounts() -> list[dict[str, Any]]:
    """读 smtp.json 里的所有发件账户（兼容单账户对象 / {"accounts":[...]}）。"""
    try:
        with open(SMTP_CFG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:  # noqa: BLE001
        print("读取 SMTP 配置失败: %s" % e)
        return []
    if not isinstance(cfg, dict):
        return []
    accs = cfg.get("accounts")
    if not isinstance(accs, list):
        accs = [cfg]
    return [a for a in accs
            if isinstance(a, dict) and a.get("host") and a.get("user")]


def check_account(acc: dict[str, Any]) -> tuple[bool, str]:
    """对单个账户做 SMTP 登录测试。返回 (是否健康, 说明)。不发送任何邮件。"""
    host = str(acc.get("host") or "")
    port = int(acc.get("port") or (465 if acc.get("use_ssl", True) else 587))
    user = str(acc.get("user") or "")
    pw = str(acc.get("pass") or "")
    use_ssl = bool(acc.get("use_ssl", port == 465))
    try:
        if use_ssl:
            s = smtplib.SMTP_SSL(host, port, timeout=20)
        else:
            s = smtplib.SMTP(host, port, timeout=20)
        try:
            if not use_ssl:
                s.ehlo()
                s.starttls(context=ssl.create_default_context())
                s.ehlo()
            s.login(user, pw)
        finally:
            try:
                s.quit()
            except Exception:  # noqa: BLE001
                pass
        return True, "%s:%s 登录正常" % (host, port)
    except Exception as e:  # noqa: BLE001
        return False, "%s:%s 登录失败：%s" % (host, port, (str(e) or type(e).__name__)[:140])


def _load_json(p: Path, default: dict) -> dict:
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else default
    except Exception:  # noqa: BLE001
        return default


def _save_json(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(p) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, str(p))


def platform_key(acc: dict[str, Any]) -> str:
    """告警事件里的稳定标识（与邮箱地址一一对应）。"""
    return "mail_" + re.sub(r"[^A-Za-z0-9@._-]", "_", str(acc.get("user") or "?"))


def display_name(acc: dict[str, Any]) -> str:
    host = str(acc.get("host") or "")
    label = "QQ邮箱" if "qq.com" in host else (
        "163邮箱" if "163.com" in host else "邮箱")
    return "%s(%s)" % (label, acc.get("user") or "?")


def append_alert(key: str, name: str, detail: str) -> bool:
    """追加一条未读告警；同 key 同 to 未读时不重复。返回是否真的新增。"""
    doc = _load_json(ALERT_PATH, {})
    events = [e for e in (doc.get("events") or []) if isinstance(e, dict)]
    if any(e.get("platform") == key and e.get("to") == "broken" and not e.get("ack")
           for e in events):
        return False
    events.append({"ts": int(time.time()), "platform": key, "name": name,
                   "from": "healthy", "to": "broken",
                   "detail": detail[:160], "ack": False})
    events = events[-100:]
    _save_json(ALERT_PATH, {
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "unseen": sum(1 for e in events if not e.get("ack")),
        "events": events,
        "last_run_changes": [events[-1]],
    })
    return True


def ack_alerts(key: str) -> int:
    """邮箱恢复时，把该邮箱的未读告警自动标已读（红条自动消）。返回清除条数。"""
    doc = _load_json(ALERT_PATH, {})
    events = [e for e in (doc.get("events") or []) if isinstance(e, dict)]
    cleared = 0
    for e in events:
        if e.get("platform") == key and not e.get("ack"):
            e["ack"] = True
            cleared += 1
    if cleared:
        _save_json(ALERT_PATH, {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "unseen": sum(1 for e in events if not e.get("ack")),
            "events": events,
        })
    return cleared


def notify(msg: str) -> None:
    """走现成 webhook 推送（企业微信/钉钉通用 text 体；Bark 走 GET）。"""
    cfg = _load_json(NOTIFY_PATH, {})
    url = str(os.environ.get("VDL_HEALTH_WEBHOOK") or cfg.get("webhook") or "").strip()
    kind = str(os.environ.get("VDL_HEALTH_WEBHOOK_KIND")
               or cfg.get("kind") or "wecom").strip().lower()
    if not url:
        return
    try:
        if kind == "bark":
            from urllib.parse import quote
            from urllib.request import urlopen
            urlopen("%s/%s/%s" % (url.rstrip("/"), quote("视频工坊·邮箱告警"),
                                  quote(msg)), timeout=10)
        else:
            import urllib.request
            req = urllib.request.Request(
                url,
                data=json.dumps({"msgtype": "text", "text": {"content": msg}},
                                ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10)
    except Exception as e:  # noqa: BLE001
        print("告警推送失败: %s" % e)


def run(checker: Callable[[dict[str, Any]], tuple[bool, str]] = check_account) -> dict[str, Any]:
    """核心巡检逻辑。checker 可注入，便于离线测试状态机。"""
    dry = is_dry()
    accounts = load_accounts()
    state = _load_json(STATE_PATH, {})
    prev: dict[str, dict] = state.get("accounts") or {}
    new_state: dict[str, dict] = {}
    new_alerts: list[str] = []
    recovered: list[str] = []
    results: list[dict] = []

    for acc in accounts:
        user = str(acc.get("user") or "")
        key = platform_key(acc)
        name = display_name(acc)
        ok, detail = checker(acc)
        status = "healthy" if ok else "broken"
        new_state[user] = {"status": status, "detail": detail,
                           "checked_at": int(time.time())}
        results.append({"user": user, "status": status, "detail": detail})

        old = (prev.get(user) or {}).get("status")
        if old is None:
            # 首轮：健康静默；故障要报（专门监控，不能漏掉上线时就坏着的账户）
            if not ok and not dry:
                if append_alert(key, name, detail):
                    new_alerts.append("%s：%s" % (name, detail))
        elif old == "broken" and ok:
            if not dry:
                ack_alerts(key)
            recovered.append(name)
        elif old != "broken" and not ok:
            if not dry:
                if append_alert(key, name, detail):
                    new_alerts.append("%s：%s" % (name, detail))

    if not dry:
        _save_json(STATE_PATH, {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "accounts": new_state,
        })
        if new_alerts:
            notify("【视频工坊·邮箱通道告警】\n%s\n\n"
                   "点「忘记密码」可能收不到验证码，请尽快重新生成授权码。"
                   % "\n".join(new_alerts))

    return {"accounts": results, "new_alerts": new_alerts,
            "recovered": recovered, "dry": dry}


def main() -> int:
    res = run()
    for r in res["accounts"]:
        print("%-6s %-28s %s" % (r["status"], r["user"], r["detail"]))
    if res["new_alerts"]:
        print("⚠️ 新增告警 %d 条：后台首屏红条 + webhook 已推送" % len(res["new_alerts"]))
    if res["recovered"]:
        print("✅ 已恢复：%s（对应红条自动消除）" % "、".join(res["recovered"]))
    if res["dry"]:
        print("[DRY] 未写告警/状态、未推送")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
