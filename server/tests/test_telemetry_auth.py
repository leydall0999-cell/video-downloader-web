"""遥测端点鉴权守卫（安全审计 F-01）—— 公网匿名写入缺口回归。

缺陷（2026-12-09 审计实测）：
  `/api/telemetry/report` 的 `_token_ok()` 在 VDL_TELEMETRY_TOKEN 未配置时
  无条件放行；生产 vdl-web 从未配该变量 ⇒ 公网 curl 实测 HTTP 200 {"ok":true}，
  任何人都能伪造解析失败记录污染后台「解析需求榜」。

修复口径：
  1. 必须带 X-Telemetry-Token 头；服务端两把钥匙都未配时 fail-closed；
  2. 钥匙 = VDL_TELEMETRY_TOKEN（专用）或 VDL_COOKIE_SYNC_TOKEN（桌面端启动
     即从 cloud_sync.json 注入的现成共享令牌，存量 App 无需新配置）；
  3. 用 hmac.compare_digest 常量时间比较，防时序侧信道。

设计约束：
  · 变异测试：把 fail-closed 改回 `return True`、去掉 cookie token 兜底、
    或把 compare_digest 换成 `==`，本守卫必须变红；
  · 隔离：只调 `_token_ok` / `report` 的鉴权分支，不写真实日志、不发网络。

运行：python tests/test_telemetry_auth.py   （无需网络）
"""
import os
import sys
import tempfile
import types
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER))

import routers.telemetry as T  # noqa: E402

FAILS = []
_KEYS = ("VDL_TELEMETRY_TOKEN", "VDL_COOKIE_SYNC_TOKEN")


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def req(token=None):
    """最小请求替身：只暴露 headers，避免起服务。"""
    headers = {} if token is None else {"X-Telemetry-Token": token}
    return types.SimpleNamespace(headers=headers)


def main():
    saved = {k: os.environ.get(k) for k in _KEYS}
    try:
        # ① fail-closed：两把钥匙都没配 ⇒ 一律拒绝（含无头 / 任意令牌）
        for k in _KEYS:
            os.environ.pop(k, None)
        check("未配任何令牌：无头拒绝", T._token_ok(req()) is False)
        check("未配任何令牌：带令牌也拒绝", T._token_ok(req("anything")) is False)

        # ② 专用令牌
        os.environ["VDL_TELEMETRY_TOKEN"] = "dedicated-secret"
        check("专用令牌：无头拒绝", T._token_ok(req()) is False)
        check("专用令牌：正确值通过", T._token_ok(req("dedicated-secret")) is True)
        check("专用令牌：错误值拒绝", T._token_ok(req("wrong")) is False)
        os.environ.pop("VDL_TELEMETRY_TOKEN")

        # ③ cookie sync 令牌兜底（存量 App 的现实路径）
        os.environ["VDL_COOKIE_SYNC_TOKEN"] = "cookie-sync-secret"
        check("cookie令牌兜底：正确值通过", T._token_ok(req("cookie-sync-secret")) is True)
        check("cookie令牌兜底：错误值拒绝", T._token_ok(req("wrong")) is False)

        # ④ 两把钥匙并存：任一命中即可
        os.environ["VDL_TELEMETRY_TOKEN"] = "dedicated-secret"
        check("两钥匙并存：专用令牌通过", T._token_ok(req("dedicated-secret")) is True)
        check("两钥匙并存：cookie令牌通过", T._token_ok(req("cookie-sync-secret")) is True)

        # ⑤ 常量时间比较（源码级守卫，防改回 ==）
        src = (SERVER / "routers" / "telemetry.py").read_text(encoding="utf-8")
        check("使用 hmac.compare_digest 常量时间比较", "hmac.compare_digest" in src)

        # ⑥ report 端点：无令牌拒绝；持令牌放行但不污染真实日志（临时数据目录）
        os.environ.pop("VDL_TELEMETRY_TOKEN", None)
        os.environ["VDL_COOKIE_SYNC_TOKEN"] = "cookie-sync-secret"
        r = T.report({"kind": "resolve_fail", "host": "audit-no-token.example",
                      "path_hash": "0123456789abcdef"}, req())
        check("report 无令牌返回 forbidden", r == {"ok": False, "error": "forbidden"}, str(r))
        old_data = os.environ.get("VDL_DATA_DIR")
        os.environ["VDL_DATA_DIR"] = tempfile.mkdtemp(prefix="vdl_telemetry_auth_")
        try:
            r2 = T.report({"kind": "resolve_fail", "host": "audit-with-token.example",
                           "path_hash": "0123456789abcdef"}, req("cookie-sync-secret"))
            check("report 持令牌放行（不因鉴权误伤）", r2 == {"ok": True}, str(r2))
        finally:
            if old_data is None:
                os.environ.pop("VDL_DATA_DIR", None)
            else:
                os.environ["VDL_DATA_DIR"] = old_data
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print("🎉 遥测鉴权守卫全部通过" if not FAILS else f"❌ 失败 {len(FAILS)} 项: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
