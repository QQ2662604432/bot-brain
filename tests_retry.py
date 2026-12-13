#!/usr/bin/env python3
"""tests_retry.py — 不碰真服务器，用假 bus 证明：
  1) 动作失败 → 执行器自己重试（≤8 轮），不等人
  2) 只信世界真相：op 说 done 但背包/方块没变 → 不算成功
"""
from __future__ import annotations

import sys
import time

import contract as C
from executor import Executor

SEED = (-50, 70, -50)


class FakeBus:
    """最小可用的假 mod：只实现 chop 场景。"""

    def __init__(self, reject_first: int = 0, lie: bool = False):
        self.reject_first = reject_first
        self.lie = lie           # True: op 说 done，世界不变
        self.chop_calls = 0
        self.chopped = False
        self.active = False
        self.phase = "idle"
        self.ticks = 0
        self.logs = 0

    def op(self, payload, timeout=None):
        op = payload.get("op")
        if op == "state":
            if self.active:
                self.ticks += 1
                if self.ticks >= 3:
                    self.active = False
                    self.phase = "done"
                    if not self.lie:
                        self.chopped = True
                        self.logs = 1
            return {"type": "state", "online": True, "pos": [0.0, 64.0, 0.0],
                    "yaw": 0.0, "health": 20.0, "max_health": 20.0, "food": 20,
                    "dead": False, "entities": [], "day_time": 1000, "is_night": False,
                    "chop": {"active": self.active, "phase": self.phase,
                             "tree_logs": 1, "tree_chopped": 1 if self.chopped else 0,
                             "remaining": 0 if self.chopped else 1, "logs_chopped": 0,
                             "trees_done": 1 if self.chopped else 0, "walking": False},
                    "path": {"active": False, "done": True, "mode": "chop"}}
        if op == "chop_tree":
            if payload.get("cancel"):
                self.active = False
                return {"type": "chop_tree", "ok": True, "cancelling": self.active}
            self.chop_calls += 1
            if self.chop_calls <= self.reject_first:
                return {"type": "chop_tree", "ok": False,
                        "error": "a chop task is already running"}
            self.active, self.phase, self.ticks = True, "chopping", 0
            return {"type": "chop_tree", "ok": True, "task_id": self.chop_calls}
        if op == "stop_path":
            return {"type": "ack"}
        if op == "block":
            p = tuple(int(v) for v in payload["pos"])
            name = "Oak Log" if (p == SEED and not self.chopped) else "Air"
            return {"type": "block", "pos": list(p), "name": name}
        if op == "blocks":
            center = tuple(int(v) for v in payload["pos"])
            r = int(payload.get("radius") or 1)
            out = []
            if not self.chopped and max(abs(SEED[0] - center[0]),
                                        abs(SEED[1] - center[1]),
                                        abs(SEED[2] - center[2])) <= r:
                out.append({"pos": list(SEED), "name": "Oak Log"})
            return {"type": "blocks", "blocks": out}
        if op == "inventory":
            slots = [{"slot": 36, "item": "Oak Log", "count": self.logs}] if self.logs else []
            return {"type": "inventory", "slots": slots}
        return {"ok": True}

    # Executor 直接用这些糖方法
    def state(self):
        return self.op({"op": "state"})

    def inventory(self):
        return self.op({"op": "inventory"})

    def block(self, pos):
        return self.op({"op": "block", "pos": list(pos)})

    def blocks(self, center, radius=8, contains=None, limit=512):
        out = self.op({"op": "blocks", "pos": list(center), "radius": radius})["blocks"]
        if contains:
            out = [b for b in out if contains.lower() in b["name"].lower()]
        return out

    def stop_path(self):
        self.op({"op": "stop_path"})


def contract(seed=SEED):
    return C.make_contract("去砍一棵树", {"subgoals": [
        {"skill": "fell_tree", "args": {"pos": list(seed)}, "why": "test"}]},
        spec={"kind": "chop", "min_logs": 1})


def run(name, bus, max_rounds=8):
    events = []
    ex = Executor(bus, {"trees": []}, max_rounds=max_rounds,
                  emit=lambda k, m: events.append((k, m)))
    t = time.time()
    res = ex.run(contract())
    print("── %s ──" % name)
    print("  ok=%s verified=%s rounds=%d %.1fs" % (res.ok, res.verified, res.rounds, time.time() - t))
    print("  summary:", res.summary[:160])
    for k, m in events:
        if k in ("retry", "progress", "act"):
            print("   ", k, m[:110])
    return res, events


def main():
    ok = True

    bus = FakeBus(reject_first=2)
    res, _ = run("临时失败两次 → 自己重试成功", bus)
    ok &= res.ok and res.verified and 1 <= res.rounds <= 8 and bus.chop_calls == 3

    bus = FakeBus(reject_first=99)
    res, _ = run("一直被拒 → 8 轮后停手（不无限等）", bus, max_rounds=8)
    ok &= (not res.ok) and res.rounds == 8

    bus = FakeBus(lie=True)
    res, _ = run("op 说完成但世界没变 → 判失败（不信自报）", bus, max_rounds=2)
    ok &= (not res.ok) and (not res.verified)

    print("\n重试/真相自检", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
