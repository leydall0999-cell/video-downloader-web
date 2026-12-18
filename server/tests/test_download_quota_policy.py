"""守卫（2026-12-18 用户定稿的下载配额口径）：
  1. 游客：累计 7 次下载体验（不按天），用完统一引导注册；前后端次数一致；
  2. 登录非会员：3 次/日；
  3. 会员：1000 次/日（不变）。
纯文本解析，不 import app（本机无 requests/fastapi 依赖也能跑）。
运行：cd server && python3 tests/test_download_quota_policy.py
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # video-downloader/
SERVER = ROOT / "server"

core_src = (SERVER / "routers" / "core.py").read_text(encoding="utf-8")
mem_src = (SERVER / "membership.py").read_text(encoding="utf-8")
app_js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")

Q = "[\"']"   # 单/双引号通用


def _int_after(src: str, pattern: str) -> int:
    m = re.search(pattern, src, re.S)
    assert m, f"源码里匹配不到：{pattern}"
    return int(m.group(1))


# ---- 1. 游客累计 7 次 ----
guest_server = _int_after(core_src, r"(?m)^_GUEST_FREE_DOWNLOADS\s*=\s*(\d+)")
assert guest_server == 7, f"server 游客免费次数应为 7，实为 {guest_server}"

m = re.search(r"const\s+GUEST_FREE_DL\s*=\s*(\d+)", app_js)
assert m, "前端找不到 GUEST_FREE_DL"
guest_web = int(m.group(1))
assert guest_web == guest_server, f"前后端游客次数不一致：web={guest_web} server={guest_server}"

# 用尽文案必须含「登录」（前端 needLogin 正则据此弹框），且说明共 7 次
exhausted = re.search(r'_GUEST_EXHAUSTED_MSG\s*=\s*"([^"]+)"', core_src).group(1)
assert "登录" in exhausted, "游客用尽文案必须含「登录」以触发前端弹框"
assert "7" in exhausted, "游客用尽文案应说明共 7 次"

# ---- 2. 登录非会员 3 次/日 ----
free_download = _int_after(mem_src, Q + r"download" + Q + r"\s*:\s*(\d+)")
# 上面这条会先命中 DAILY_QUOTA_LIMITS(会员1000)——所以要限定在 FREE_DAILY_LIMITS 段内
free_block = mem_src.split("FREE_DAILY_LIMITS: dict", 1)[1].split("}", 1)[0]
free_download = _int_after(free_block, Q + r"download" + Q + r"\s*:\s*(\d+)")
assert free_download == 3, f"登录非会员下载应为 3 次/日，实为 {free_download}"

# 会员档 download 保持 1000
member_block = mem_src.split("DAILY_QUOTA_LIMITS: dict", 1)[1].split("}", 1)[0]
member_download = _int_after(member_block, Q + r"download" + Q + r"\s*:\s*(\d+)")
assert member_download == 1000, f"会员下载应保持 1000 次/日，实为 {member_download}"

# FEATURE_USAGE_DEFS 里 video_parse 的 free_limit 同步为 3
vp_line = next((ln for ln in mem_src.splitlines() if "video_parse" in ln and "free_limit" in ln), "")
assert vp_line, "FEATURE_USAGE_DEFS 里找不到 video_parse 的 free_limit 行"
vp_free = _int_after(vp_line, r"free_limit" + Q + r"\s*:\s*(\d+)")
assert vp_free == 3, f"video_parse 权益展示 free_limit 应同步为 3，实为 {vp_free}"

print(f"✅ 游客累计 {guest_server} 次（前后端一致）· 登录非会员 {free_download} 次/日 · 会员 {member_download} 次/日")
