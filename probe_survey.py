#!/usr/bin/env python3
"""probe_survey.py — 现场看一次 survey 的结果（不动手）。"""
import sys, json, time
sys.path.insert(0, "/home/chiba/shelf/tools/bot-brain")
from bus import Bus
from executor import Executor

b = Bus()
st = b.state()
print("pos", [round(v, 1) for v in st["pos"]], "hp", st.get("health"), "chop", (st.get("chop") or {}).get("phase"))
ex = Executor(b, {"trees": []}, emit=lambda k, m: print(" ", k, m))
t = time.time()
info = ex.survey(max_ring=5)
print("survey %.1fs" % (time.time() - t), info)
b.close()
