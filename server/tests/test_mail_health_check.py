#!/usr/bin/env python3
"""邮箱通道巡检 · 告警状态机回归（2026-12-18）。

把「授权码失效要能被发现」的语义钉死，防止以后改坏还不自知：
  1. 首轮健康不报、首轮故障要报（专门监控不能漏掉上线时就坏着的账户）；
  2. healthy→broken 报，broken→healthy 自动清红条，同档不重复；
  3. 同一邮箱同一故障未读时不重复堆叠；清掉后再次故障会重新报；
  4. 多账户独立判定，一个坏一个好互不干扰；
  5. 恢复时只清该邮箱的告警，不动别的邮箱/平台告警；
  6. DRY 模式不写任何文件、不推送。

运行：
    cd server && python tests/test_mail_health_check.py
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp(prefix="vdl_test_mail_health_")
os.environ["VDL_SMTP_CONFIG"] = os.path.join(_TMP, "smtp.json")
os.environ["VDL_MAIL_STATE"] = os.path.join(_TMP, "state.json")
os.environ["VDL_HEALTH_ALERT_OUT"] = os.path.join(_TMP, "alerts.json")
os.environ["VDL_HEALTH_NOTIFY_CONFIG"] = os.path.join(_TMP, "notify.json")

import mail_health_check as M  # noqa: E402

ACCS = [
    {"host": "smtp.qq.com", "user": "qq@qq.com", "pass": "x", "port": 465, "use_ssl": True},
    {"host": "smtp.163.com", "user": "n@163.com", "pass": "x", "port": 465, "use_ssl": True},
]
with open(os.environ["VDL_SMTP_CONFIG"], "w", encoding="utf-8") as f:
    json.dump({"accounts": ACCS}, f)


def _must(cond, msg):
    if not cond:
        raise AssertionError("FAIL: " + msg)
    print("  ok -", msg)


def _alerts():
    try:
        with open(os.environ["VDL_HEALTH_ALERT_OUT"], encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"events": [], "unseen": 0}


def _checker(table):
    def c(acc):
        ok = table.get(acc["user"], True)
        return (ok, "正常" if ok else "535 授权码失效")
    return c


def _reset():
    for k in ("VDL_MAIL_STATE", "VDL_HEALTH_ALERT_OUT"):
        p = os.environ[k]
        if os.path.exists(p):
            os.remove(p)
    os.environ["VDL_MAIL_DRY"] = ""


print("=== 1. 首轮健康静默 ===")
_reset()
r = M.run(_checker({"qq@qq.com": True, "n@163.com": True}))
_must(not r["new_alerts"], "首轮全健康不报")
_must(len(r["accounts"]) == 2, "遍历到全部账户")

print("=== 2. 首轮故障要报 ===")
_reset()
r = M.run(_checker({"qq@qq.com": False, "n@163.com": True}))
_must(len(r["new_alerts"]) == 1 and "qq@qq.com" in r["new_alerts"][0],
      "首轮 QQ 故障立即告警")
_must(_alerts()["unseen"] == 1, "未读红条=1")
_must(len(r["accounts"]) == 2, "一个坏不影响遍历另一个")

print("=== 3. 同档不重复堆叠 ===")
r = M.run(_checker({"qq@qq.com": False, "n@163.com": True}))
_must(not r["new_alerts"], "broken→broken 不重复报")
_must(_alerts()["unseen"] == 1, "未读仍=1（未堆叠）")

print("=== 4. 恢复自动清红条 ===")
r = M.run(_checker({"qq@qq.com": True, "n@163.com": True}))
_must(r["recovered"] and "qq@qq.com" in r["recovered"][0], "broken→healthy 记录恢复")
_must(_alerts()["unseen"] == 0, "恢复后红条清零")

print("=== 5. 清掉后再故障会重新报 ===")
r = M.run(_checker({"qq@qq.com": False, "n@163.com": True}))
_must(len(r["new_alerts"]) == 1, "再次故障重新告警")

print("=== 6. 恢复只清本邮箱，不动其它事件 ===")
doc = _alerts()
doc["events"].append({"ts": 1, "platform": "iqiyi", "name": "爱奇艺",
                      "from": "healthy", "to": "broken", "detail": "x", "ack": False})
doc["unseen"] = sum(1 for e in doc["events"] if not e.get("ack"))
with open(os.environ["VDL_HEALTH_ALERT_OUT"], "w", encoding="utf-8") as f:
    json.dump(doc, f)
r = M.run(_checker({"qq@qq.com": True, "n@163.com": True}))
after = _alerts()
_must(all(e.get("ack") for e in after["events"]
          if e.get("platform", "").startswith("mail_")), "该邮箱事件已标已读")
_must(any((not e.get("ack")) for e in after["events"]
          if e.get("platform") == "iqiyi"), "其它平台未读事件不受影响")

print("=== 7. DRY 模式不落盘 ===")
_reset()
os.environ["VDL_MAIL_DRY"] = "1"
r = M.run(_checker({"qq@qq.com": False, "n@163.com": True}))
_must(r["dry"] is True, "DRY 标记生效")
_must(not os.path.exists(os.environ["VDL_MAIL_STATE"]), "DRY 不写状态文件")
_must(not os.path.exists(os.environ["VDL_HEALTH_ALERT_OUT"]), "DRY 不写告警文件")

print("\nALL PASS")
