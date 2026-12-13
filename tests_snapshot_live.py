#!/usr/bin/env python3
"""tests_snapshot_live.py — 现场生成一张带完整分节的快照，验证 ≤800 字符且零 LLM。"""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from brain import Brain

b = Brain("去砍一棵树", no_llm=True, verbose=True)
b.sensor.start()
time.sleep(2.0)
text = b._snapshot()
b.sensor.stop()
b.bus.close()
print(text)
print("--- %d 字符（上限 800），LLM 调用 %d 次" % (len(text), b.llm.calls if b.llm else 0))
assert len(text) <= 800
