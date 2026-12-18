#!/usr/bin/env python3
"""守卫 admin_story_models：不泄露 key、免费标注/顺序/用量合并正确。纯函数级，隔离文件。"""
import json, os, sys, tempfile, types
from pathlib import Path

tmp = tempfile.mkdtemp(prefix="story_models_")
gateway = Path(tmp) / "story_upstreams.json"
usage = Path(tmp) / "usage.jsonl"

gateway.write_text(json.dumps({
    "doubao_daily_cap": 1900000,
    "models": {
        "glm-4-flash": {"order": 3, "role": "备2", "vendor": "智谱GLM",
                        "free": "免费", "note": "永久免费", "api_key": "REAL_SECRET_KEY_GLM_123456"},
        "doubao-seed-evolving": {"order": 1, "role": "主", "vendor": "豆包·火山引擎",
                        "free": "返利额度内≈免费", "note": "软上限190万", "api_key": "REAL_SECRET_KEY_DOUBAO_X"},
        "glm-4.5-flash": {"order": 2, "role": "备1", "vendor": "智谱GLM",
                        "free": "免费", "note": "免费档", "api_key": "REAL_SECRET_KEY_45_ABCDEF"},
    }
}, ensure_ascii=False), encoding="utf-8")

import time
now = int(time.time())
with usage.open("w", encoding="utf-8") as f:
    f.write(json.dumps({"ts": now, "model": "doubao-seed-evolving", "ok": True,
                        "prompt_tokens": 100, "completion_tokens": 20}) + "\n")
    f.write(json.dumps({"ts": now, "model": "doubao-seed-evolving", "ok": False,
                        "prompt_tokens": 50, "completion_tokens": 0}) + "\n")
    f.write(json.dumps({"ts": now, "model": "glm-4-flash", "ok": True,
                        "prompt_tokens": 10, "completion_tokens": 5}) + "\n")

# 伪造 app 内核，提供 require_admin + 环境指向隔离文件
sys.modules["app"] = types.SimpleNamespace(require_admin=lambda r: None)

_here = Path(__file__).resolve().parent          # server/tests
_admin = _here.parent / "routers" / "admin.py"  # server/routers/admin.py
admin_src = _admin.read_text(encoding="utf-8")
# 抽取 admin_story_models 函数体单独执行（避开 admin.py 顶部大量依赖）
start = admin_src.index("@router.get(\"/api/admin/story-models\")")
end = admin_src.index("@router.get(\"/api/admin/audit\")")
snippet = admin_src[start:end]
# 去掉装饰器行和 def 的 router 依赖
snippet = snippet.replace('@router.get("/api/admin/story-models")\n', '')
ns = {"Any": __import__("typing").Any, "Request": object,
      "require_admin": lambda r: None, "_JSON_PATH": gateway, "_USAGE_PATH": usage}
# 用环境变量让它指向隔离文件
os.environ["VDL_GATEWAY_HOME"] = str(tmp)
os.environ["VDL_GATEWAY_USAGE_FILE"] = str(usage)
exec(compile(snippet, "snippet", "exec"), ns)

d = ns["admin_story_models"](days=30, request=None)

def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)

check(d["ok"] is True, "接口 ok")
models = d["models"]
check([m["model"] for m in models] == ["doubao-seed-evolving", "glm-4.5-flash", "glm-4-flash"],
      "按 order 排序：主→备1→备2")
blob = json.dumps(d, ensure_ascii=False)
for secret in ("REAL_SECRET_KEY_GLM_123456", "REAL_SECRET_KEY_DOUBAO_X", "REAL_SECRET_KEY_45_ABCDEF"):
    check(secret not in blob, "不泄露真实 key: " + secret[:20])
check(all(m["key_configured"] for m in models), "key_configured 汇总为真")
d0 = models[0]
check(d0["calls"] == 2 and d0["ok"] == 1, "豆包调用2次成功1次")
check(d0["prompt_tokens"] == 150 and d0["completion_tokens"] == 20, "token 合并正确")
check("免费" in d0["free"], "免费标注透传")
check(d["doubao_daily_cap"] == 1900000, "软上限透传")
g2 = models[2]
check(g2["calls"] == 1 and g2["prompt_tokens"] == 10, "第三家用量正确")
print("ALL PASS")
