"""server/routers/telemetry.py — 桌面端（Mac/Win App）解析遥测回写端点。

背景（2026-11-03 · 平台健康巡检第 3 步）：
  巡检的「成功遥测」与「失败需求」原本只来自网页版（ECS 本机 /api/resolve 成功时
  落 .resolve_success.log）。但 App 才是主力端，App 解析成功/失败**完全没回写**，
  导致巡检只反映网页版这一小撮流量，对主力端失明。

  本端点接收 App **异步**上报的 host 级记录（**绝不带原始 URL / 标题**，与网页版
  同源口径），写入与网页版**同一份** ECS 本机日志：
      resolve_ok     → platform_telemetry.record_success(host, key)
      resolve_fail   → resolve_demand.record_demand(host, category=..., path_hash=...)
  巡检（platform_health_check._load_evidence）**零改动**即可消费，从而反映真实主力端。

鉴权（2026-12-09 安全审计 F-01 收紧）：
  必须持 `X-Telemetry-Token` 头，值与服务端 `VDL_TELEMETRY_TOKEN` 或
  `VDL_COOKIE_SYNC_TOKEN` 任一相同才放行；**两者都未配置时 fail-closed（拒绝）**。
  · 为什么复用 cookie sync token：桌面端启动就会从 ~/.videodownloader/cloud_sync.json
    把它注入 VDL_COOKIE_SYNC_TOKEN，无需新增客户端配置即可继续上报；
  · 旧版「未配置即放行」是过渡期设计，实测公网可匿名写入（curl 200 ok:true），
    虽刷不爆磁盘（60s 节流 + 2MB 截断）但可伪造需求记录污染需求榜，故收紧。

隐私（2026-12-09 收紧）：只收 host + 路径指纹 `sha256(path)[:16]`。新客户端发
`path_hash`；旧客户端若仍发 `url`，这里**立即哈希后丢弃原文**，绝不落库/二次上报。
record_success / record_demand 内部同样不存原始 URL。
任何异常一律静默返回 ok:false，绝不抛 5xx 影响主流程。
"""
from __future__ import annotations

import hmac
import os
import time
from typing import Any, Optional

from fastapi import APIRouter, Body, Request

router = APIRouter()


def _token_ok(request: Request) -> bool:
    """持令牌才放行；服务端两把钥匙都未配时 fail-closed（F-01）。

    两把钥匙：`VDL_TELEMETRY_TOKEN`（专用）优先，`VDL_COOKIE_SYNC_TOKEN`（桌面端
    启动即注入的现成共享令牌）兜底——后者让存量 App 无需改配置即可继续上报。
    """
    got = (request.headers.get("X-Telemetry-Token") or "").strip()
    if not got:
        return False
    for name in ("VDL_TELEMETRY_TOKEN", "VDL_COOKIE_SYNC_TOKEN"):
        tok = (os.environ.get(name) or "").strip()
        if tok and hmac.compare_digest(got, tok):
            return True
    return False


def _host_ok(host: str) -> bool:
    h = (host or "").strip().lower()
    # 只收合法域名：无空格/斜杠、含点。record_* 进一步约束。
    return bool(h) and "/" not in h and " " not in h and "." in h


@router.post("/api/telemetry/report")
def report(payload: dict = Body(default=None), request: Request = None) -> dict:
    """接收桌面端异步上报的解析成功/失败（host 级，不收 URL）。"""
    try:
        if not _token_ok(request):
            return {"ok": False, "error": "forbidden"}
        body = payload if isinstance(payload, dict) else {}
        kind = str(body.get("kind") or "").strip()
        host = str(body.get("host") or "").strip().lower()
        key = str(body.get("key") or "").strip()[:64]
        if not _host_ok(host):
            return {"ok": False, "error": "bad_host"}
        if kind == "resolve_ok":
            try:
                import platform_telemetry
                platform_telemetry.record_success(host, key)
            except Exception:  # noqa: BLE001
                return {"ok": False, "error": "write_failed"}
            return {"ok": True}
        if kind == "resolve_fail":
            category = str(body.get("category") or "unsupported_platform")[:40]
            # 新客户端发 path_hash；旧客户端发 url → 立即哈希，原文绝不落库。
            ph = str(body.get("path_hash") or "")[:64]
            if not ph:
                try:
                    import resolve_demand as _rd
                    ph = _rd.path_fingerprint(str(body.get("url") or "")[:200])
                except Exception:  # noqa: BLE001
                    ph = ""
            try:
                import resolve_demand
                # 显式传 path_hash 避免 record_demand 对指纹再哈希一次。
                resolve_demand.record_demand(host, category=category, path_hash=ph)
            except Exception:  # noqa: BLE001
                return {"ok": False, "error": "write_failed"}
            return {"ok": True}
        return {"ok": False, "error": "bad_kind"}
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "error"}
