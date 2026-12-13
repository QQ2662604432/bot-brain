#!/usr/bin/env python3
import sys, json, time
sys.path.insert(0, "/home/chiba/shelf/tools/bot-brain")
from bus import Bus
b = Bus()
st = b.state()
print("pos", st["pos"], "hp", st.get("health"), "dead", st.get("dead"))
print("day_time", st.get("day_time"), "is_night", st.get("is_night"), "light", st.get("sky_light"))
print("food", st.get("food"), "armor", st.get("armor"))
print("chop", json.dumps(st.get("chop"), ensure_ascii=False)[:200])
from collections import Counter
print("entities", len(st.get("entities") or []), Counter(e["name"] for e in st.get("entities") or []).most_common(8))
inv = b.inventory()
print("inv", [(s["item"], s["count"]) for s in inv["slots"] if s.get("item")])
b.close()
