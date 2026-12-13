#!/usr/bin/env python3
"""tests_guard_live.py — 对真实世界验证硬拦截：家具原木（屋里那根）不许砍。"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bus import Bus
from executor import Executor
import contract as C

FURNITURE_LOG = (0, 0, 0)   # 改成你自己基地里那根装饰原木的坐标（旁边全是箱子/工作台）

b = Bus()
ex = Executor(b, {"trees": []}, emit=lambda k, m: print("EMIT", k, m))
st = b.state()
print("bot:", [round(v, 1) for v in st["pos"]], "hp", st.get("health"))

near = ex.guard.near_protected(FURNITURE_LOG, radius=4)
print("4 格内受保护方块:", {str(k): v for k, v in list(near.items())[:8]}, "共", len(near))

res = ex.sk_fell_tree(type("Ctx", (), {"data": {}, "baseline": {}})(), pos=list(FURNITURE_LOG))
print("砍家具原木结果: ok=%s code=%s evidence=%s" % (res.ok, res.code, res.evidence))
assert not res.ok and res.code == "protected_tree", res

info = ex.tree_info(FURNITURE_LOG)
print("tree_info:", {k: info[k] for k in ("tree", "logs", "leaves", "furniture", "protected")})
assert info["tree"] is False
print("\n硬拦截 ✓：家具原木不被当成树，4 格内有床/箱子/工作台时拒绝砍")
b.close()
