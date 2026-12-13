#!/usr/bin/env python3
"""executor.py — 分层执行：子目标 → 技能 → 世界真相验证 → 局部纠错（≤8 轮）。

原则（设计 §1）：
  * 不信 op 的自报。每个技能结束都用世界真相复核：读方块 / 读背包 / 读位置。
    返回分 done（动作说完了）和 verified（世界真的变了）。
  * 每次失败按规则挑一个局部修正（换站位 / 取消重发 / 换种子 / 停路径），
    不花 LLM，最多 8 轮；超过就交回大脑重规划。
  * 破坏/移动前有硬拦截：床、箱子、工作台被盯住，少一个立刻 stop_path + 上报。
  * 只回一行结论（≤800 字符）。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import contract as C
from bus import Bus, BusError

Pos = Tuple[int, int, int]


# ── results / errors ────────────────────────────────────────────────────────

@dataclass
class SkillResult:
    ok: bool
    verified: bool = False
    evidence: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    stalled: bool = False
    code: str = ""
    elapsed: float = 0.0


@dataclass
class ExecResult:
    ok: bool
    verified: bool
    summary: str
    evidence: str = ""
    rounds: int = 0
    stalled: bool = False
    failed_skill: str = ""
    data: Dict[str, Any] = field(default_factory=dict)


class ProtectedViolation(RuntimeError):
    def __init__(self, pos: Pos, name: str):
        super().__init__("受保护方块 %s @%s 不见了" % (name, pos))
        self.pos, self.name = pos, name


# ── guard: 硬拦截 ───────────────────────────────────────────────────────────

class Guard:
    """盯着受保护方块的位置，动作期间轮询；少一个就是违规。"""

    def __init__(self, bus: Bus, emit: Optional[Callable] = None):
        self.bus = bus
        self.emit = emit or (lambda *a, **k: None)
        self.watched: Dict[Pos, str] = {}

    def near_protected(self, center: Sequence[float], radius: int = 6) -> Dict[Pos, str]:
        found: Dict[Pos, str] = {}
        for b in self.bus.blocks(center, radius=min(8, radius), limit=512):
            if C.is_protected(b.get("name", "")):
                found[tuple(int(v) for v in b["pos"])] = b["name"]
        return found

    def arm(self, center: Sequence[float], radius: int = 6) -> None:
        for p, n in self.near_protected(center, radius).items():
            self.watched.setdefault(p, n)

    def check(self) -> None:
        for p, name in list(self.watched.items()):
            now = self.bus.block(p).get("name", "")
            if not C.is_protected(now):
                raise ProtectedViolation(p, name)

    def clear(self) -> None:
        self.watched.clear()


# ── executor ────────────────────────────────────────────────────────────────

class Executor:
    def __init__(self, bus: Bus, memory: Dict[str, Any], *,
                 max_rounds: int = 8, stall_s: float = 12.0,
                 emit: Optional[Callable[[str, str], None]] = None,
                 interrupt: Optional[Callable[[], Optional[str]]] = None):
        self.bus = bus
        self.memory = memory
        self.max_rounds = max_rounds
        self.stall_s = stall_s
        self.emit = emit or (lambda kind, msg: None)
        self.interrupt = interrupt or (lambda: None)
        self.guard = Guard(bus, emit)
        self._survey_cache: Dict[Any, Any] = {}
        self._mask_interrupt = False

    # ── small truths ────────────────────────────────────────────────────────
    def _check_interrupt(self) -> Optional[str]:
        if self._mask_interrupt:
            return None
        return self.interrupt()
    def state(self) -> Dict[str, Any]:
        return self.bus.state()
    def pos(self) -> Pos:
        p = self.state()["pos"]
        return (int(p[0]), int(p[1]), int(p[2]))

    def log_count(self) -> Tuple[int, Dict[str, int]]:
        inv = self.bus.inventory()
        total, items = 0, {}
        for s in inv.get("slots") or []:
            name = str(s.get("item") or "")
            n = norm_log(name)
            if n:
                total += int(s.get("count") or 0)
                items[name] = items.get(name, 0) + int(s.get("count") or 0)
        return total, items

    def chop(self) -> Dict[str, Any]:
        return self.state().get("chop") or {}

    def block_name(self, pos: Sequence[float]) -> str:
        return self.bus.block(pos).get("name", "")

    def is_log(self, pos: Sequence[float]) -> bool:
        return norm_log(self.block_name(pos)) is not None

    # ── survey ──────────────────────────────────────────────────────────────
    def tree_info(self, log_pos: Pos) -> Dict[str, Any]:
        """一格周围 4 格内的方块分布 → 判定它是不是一棵真树（而不是家具）。"""
        key = (log_pos[0], log_pos[1], log_pos[2])
        cached = self._survey_cache.get(key)
        if cached is not None:
            # 缓存必须用世界真相复核：树被砍掉后，旧结论会指到空气
            if cached.get("tree") and self.is_log(cached.get("lowest") or key):
                return cached
            self._survey_cache.pop(key, None)
        blocks = self.bus.blocks(log_pos, radius=4, limit=512)
        logs = [b for b in blocks if norm_log(b.get("name", ""))]
        leaves = sum(1 for b in blocks if "leaves" in b.get("name", "").lower())
        furn = [b for b in blocks if C.is_furniture(b.get("name", ""))]
        prot = [b for b in blocks if C.is_protected(b.get("name", ""))]
        lowest = min((tuple(int(v) for v in b["pos"]) for b in logs),
                     key=lambda p: p[1]) if logs else log_pos
        info = {
            "pos": log_pos, "lowest": lowest, "logs": len(logs), "leaves": leaves,
            "furniture": len(furn), "protected": len(prot),
            "furniture_names": sorted({b.get("name", "") for b in furn})[:4],
            "tree": bool(logs) and leaves >= 2 and len(logs) >= 2 and not prot and not furn,
        }
        self._survey_cache[key] = info
        return info

    def _scan_ring(self, ring: int, dx0: int, dy0: int, dz0: int) -> Dict[Pos, str]:
        found: Dict[Pos, str] = {}
        step = 8
        for gx in range(-ring * step, ring * step + 1, step):
            for gz in range(-ring * step, ring * step + 1, step):
                if max(abs(gx), abs(gz)) != ring * step:
                    continue
                for dy in (-4, 8):
                    for b in self.bus.blocks((dx0 + gx, dy0 + dy, dz0 + gz),
                                             radius=8, contains="log", limit=128):
                        p = tuple(int(v) for v in b["pos"])
                        found[p] = b.get("name", "")
        return found

    def survey(self, max_ring: int = 4) -> Optional[Dict[str, Any]]:
        """返回 {pos, lowest, logs, leaves, dist}；找不到返回 None。"""
        best = self._survey_cache.get("best")
        if best:
            seed = best.get("lowest") or best.get("pos")
            if seed and self.is_log(seed):
                return best
            self._survey_cache.pop("best", None)
        st = self.state()
        p = st["pos"]
        here = (int(p[0]), int(p[1]), int(p[2]))

        # 1) 记忆里的树先验（一次方块读，不花扫描）
        trees = list(self.memory.get("trees") or [])
        old, last = trees[:-3], trees[-3:]
        kept: List[List[int]] = []
        for t in last:
            tp = (int(t[0]), int(t[1]), int(t[2]))
            if not self.is_log(tp):
                continue  # 记忆过期：删掉
            kept.append(list(tp))
            info = self.tree_info(tp)
            if info["tree"]:
                info = dict(info)
                info["dist"] = math.dist((here[0], here[2]), (tp[0], tp[2]))
                self._survey_cache["best"] = info
                self.emit("survey", "记忆命中树 %s（%.0f格）" % (tp, info["dist"]))
                return info
        self.memory["trees"] = (old + kept)[-8:]

        # 2) 由近到远扫环
        for ring in range(0, max_ring + 1):
            logs = self._scan_ring(ring, here[0], here[1], here[2])
            cands = sorted(logs.keys(), key=lambda q: (q[0] - here[0]) ** 2 + (q[2] - here[2]) ** 2)
            for cand in cands[:8]:
                info = self.tree_info(cand)
                if not info["tree"]:
                    if C.is_protected(str(logs.get(cand, ""))) or info["protected"]:
                        self.emit("guard", "跳过家具原木 %s（周围有箱子/床/工作台）" % (cand,))
                    continue
                if not self.is_log(info["lowest"]):
                    continue  # 缓存/邻居已过期
                info = dict(info)
                info["dist"] = math.dist((here[0], here[2]), (cand[0], cand[2]))
                self._survey_cache["best"] = info
                self._remember_tree(info["lowest"])
                self.emit("survey", "找到树 %s（%d 原木，%.0f格）" % (info["lowest"], info["logs"], info["dist"]))
                return info
        return None

    def _remember_tree(self, pos: Sequence[int]) -> None:
        trees = self.memory.setdefault("trees", [])
        entry = [int(pos[0]), int(pos[1]), int(pos[2])]
        if entry not in trees:
            trees.append(entry)
        self.memory["trees"] = trees[-8:]

    # ── standing / movement ────────────────────────────────────────────────
    def stand_cell(self, target: Sequence[float]) -> Optional[Pos]:
        """在目标附近挑一个真能站的位置（脚格与头格是空气、脚下有实体）。"""
        t = (int(target[0]), int(target[1]), int(target[2]))
        blocks = {tuple(int(v) for v in b["pos"]): b.get("name", "")
                  for b in self.bus.blocks(t, radius=2, limit=512)}
        here = self.pos()

        def solid(p): return p in blocks and blocks[p] and "air" not in blocks[p].lower() \
            and "water" not in blocks[p].lower() and "lava" not in blocks[p].lower()
        def free(p): return (p not in blocks) or ("air" in blocks[p].lower())

        best = None
        for dx in range(-2, 3):
            for dz in range(-2, 3):
                for dy in (0, 1, -1):
                    p = (t[0] + dx, t[1] + dy, t[2] + dz)
                    foot, head, below = p, (p[0], p[1] + 1, p[2]), (p[0], p[1] - 1, p[2])
                    if not (free(foot) and free(head) and solid(below)):
                        continue
                    if C.is_protected(blocks.get(below, "")) or C.is_protected(blocks.get(foot, "")):
                        continue
                    d = math.dist((here[0], here[2]), (p[0], p[2]))
                    if best is None or d < best[0]:
                        best = (d, p)
        return best[1] if best else None

    def goto(self, pos: Sequence[float], tol: float = 2.0, timeout: float = 90.0) -> SkillResult:
        start = time.time()
        target = self.stand_cell(pos) or (int(pos[0]), int(pos[1]), int(pos[2]))
        near = self.guard.near_protected(target, radius=3)
        if near:
            return SkillResult(False, False, "目标 3 格内有受保护方块 %s，拒绝靠近" % list(near.values())[:2],
                               code="protected_near")
        self.guard.arm(self.pos(), 5)
        self.bus.op({"op": "goto", "pos": list(target), "exact": False})
        last_pos = None
        last_move = time.time()
        while time.time() - start < timeout:
            time.sleep(0.4)
            why = self._check_interrupt()
            if why:
                self.bus.stop_path()
                return SkillResult(False, False, why, stalled=True, code="interrupted",
                                   elapsed=time.time() - start)
            st = self.state()
            p = st["pos"]
            d = math.dist((p[0], p[2]), (target[0], target[2]))
            if last_pos is None or math.dist((p[0], p[2]), last_pos) > 0.4:
                last_pos = (p[0], p[2])
                last_move = time.time()
            path = st.get("path") or {}
            if d <= tol and not path.get("active"):
                return SkillResult(True, True, "到达 %s（距 %.1f）" % (target, d),
                                   {"pos": target, "dist": d}, elapsed=time.time() - start)
            if not path.get("active") and d > tol and time.time() - start > 2.5:
                if path.get("unreachable"):
                    return SkillResult(False, False, "Baritone 说不可达 %s" % (target,),
                                       code="unreachable", elapsed=time.time() - start)
                return SkillResult(False, False, "Baritone 停了但还差 %.1f 格（自报不可信）" % d,
                                   code="self_report_lie", elapsed=time.time() - start)
            if time.time() - last_move > self.stall_s:
                self.bus.stop_path()
                return SkillResult(False, False, "%.0f 秒没动（卡住）" % (time.time() - last_move),
                                   stalled=True, code="stalled", elapsed=time.time() - start)
            try:
                self.guard.check()
            except ProtectedViolation as e:
                self.bus.stop_path()
                raise
        self.bus.stop_path()
        return SkillResult(False, False, "走路超时 %.0f 秒" % timeout,
                           stalled=True, code="timeout", elapsed=time.time() - start)

    # ── skills ──────────────────────────────────────────────────────────────
    def sk_survey_tree(self, ctx: "Ctx", radius: int = 32, **kw) -> SkillResult:
        t0 = time.time()
        info = self.survey(max_ring=4)
        if not info:
            return SkillResult(False, False, "24~32 格内没有能砍的树（家具原木已排除）",
                               code="no_tree", elapsed=time.time() - t0)
        ctx.data["tree"] = info
        self._remember_tree(info["lowest"])
        return SkillResult(True, True, "树 %s（%d 原木，%.0f格）" % (
            info["lowest"], info["logs"], info["dist"]), dict(info), elapsed=time.time() - t0)

    def sk_fell_tree(self, ctx: "Ctx", pos: Any = None, count: int = 1, **kw) -> SkillResult:
        t0 = time.time()
        tree = ctx.data.get("tree") or self._survey_cache.get("best")
        seed = _as_pos(pos) or (tree or {}).get("lowest") or (tree or {}).get("pos")
        if not seed:
            return SkillResult(False, False, "没有树种子坐标", code="no_seed")
        seed = tuple(int(v) for v in seed)
        name = self.block_name(seed)
        if not norm_log(name):
            # LLM 可能带了过期坐标：如果扫描结果里有活树，改用它（世界真相优先）
            alt = (tree or {}).get("lowest") or (tree or {}).get("pos")
            if alt and tuple(int(v) for v in alt) != seed and self.is_log(alt):
                self.emit("retry", "给定种子 %s 不是原木(%s)，改用扫描到的 %s" % (seed, name, tuple(alt)))
                seed = tuple(int(v) for v in alt)
            else:
                return SkillResult(False, False, "种子的位置已经不是原木（%s）" % name, code="seed_gone")
        # 硬拦截：树 4 格内有床/箱子/工作台 → 不砍
        near = self.guard.near_protected(seed, radius=4)
        if near:
            return SkillResult(False, False, "树 4 格内有受保护方块 %s，拒绝砍" % list(near.values())[:2],
                               code="protected_tree")
        before_logs, _ = self.log_count()
        before_chop = self.chop()
        self.guard.arm(self.pos(), 6)
        self.guard.arm(seed, 6)
        r = self.bus.op({"op": "chop_tree", "count": max(1, int(count)), "pos": list(seed)})
        if not r.get("ok"):
            return SkillResult(False, False, "chop_tree 拒绝: %s" % (r.get("error") or r),
                               code="chop_rejected", elapsed=time.time() - t0)
        task_id = r.get("task_id")
        self.emit("act", "chop_tree#%s 开砍 %s" % (task_id, seed))

        deadline = time.time() + 240
        last_key = None
        last_progress = time.time()
        p0 = self.pos()
        last_pos = (p0[0], p0[2])
        phase = "?"
        tick = 0
        early = False
        while time.time() < deadline:
            time.sleep(0.6)
            tick += 1
            why = self._check_interrupt()
            if why:
                self.bus.op({"op": "chop_tree", "cancel": True})
                self.bus.stop_path()
                return SkillResult(False, False, why, stalled=True, code="interrupted",
                                   elapsed=time.time() - t0)
            st = self.state()
            cs = st.get("chop") or {}
            phase = str(cs.get("phase") or "?")
            key = (phase, cs.get("tree_chopped"), cs.get("remaining"),
                   cs.get("logs_chopped"), cs.get("walking"))
            if key != last_key:
                last_key = key
                last_progress = time.time()
                self.emit("progress", "chop %s %s/%s 剩%s %s" % (
                    phase, cs.get("tree_chopped"), cs.get("tree_logs"),
                    cs.get("remaining"), "走路中" if cs.get("walking") else ""))
            p = st["pos"]
            if math.dist((p[0], p[2]), last_pos) > 1.0:
                last_pos = (p[0], p[2])
                last_progress = time.time()
            try:
                self.guard.check()
            except ProtectedViolation:
                self.bus.op({"op": "chop_tree", "cancel": True})
                self.bus.stop_path()
                raise
            if phase in ("done", "failed") and not cs.get("active"):
                break
            # 树快砍完了（只剩最后一片树冠）+ 原木进背包 = 实质完成
            if tick % 5 == 0:
                remaining = int(cs.get("remaining") or 0)
                if remaining <= 1 and not self.is_log(seed):
                    now_logs, _ = self.log_count()
                    if now_logs > before_logs:
                        early = True
                        self.emit("progress", "剩 %d 根且树干已空、原木进背包 → 提前收工" % remaining)
                        break
            if time.time() - last_progress > max(self.stall_s, 20.0):
                self.bus.op({"op": "chop_tree", "cancel": True})
                self.bus.stop_path()
                return SkillResult(False, False, "砍树 %.0f 秒没进展（%s）" % (
                    time.time() - last_progress, phase), stalled=True, code="chop_stalled",
                    elapsed=time.time() - t0)
        if early:
            self.bus.op({"op": "chop_tree", "cancel": True})
            self.bus.stop_path()
        if phase == "failed":
            err = (self.chop() or {}).get("error")
            return SkillResult(False, False, "chop_tree 失败: %s" % (err or "unknown"),
                               code="chop_failed", elapsed=time.time() - t0)
        if time.time() >= deadline and phase not in ("done", "failed"):
            self.bus.op({"op": "chop_tree", "cancel": True})
            self.bus.stop_path()
            return SkillResult(False, False, "chop_tree 240 秒没结束（phase=%s）" % phase,
                               stalled=True, code="chop_timeout", elapsed=time.time() - t0)
        # ── 世界真相验证：背包原木 + 种子格已空 ──
        after_logs, items = before_logs, {}
        for _ in range(10):
            after_logs, items = self.log_count()
            if after_logs > before_logs:
                break
            time.sleep(0.8)
        seed_empty = not self.is_log(seed)
        after_chop = self.chop()
        evidence = "背包原木 %d→%d，种子格 %s，chop trees_done %s→%s" % (
            before_logs, after_logs, "已空" if seed_empty else "还是原木",
            before_chop.get("trees_done"), after_chop.get("trees_done"))
        if after_logs > before_logs and seed_empty:
            return SkillResult(True, True, evidence, {"logs_gained": after_logs - before_logs,
                                                      "seed": seed}, elapsed=time.time() - t0)
        if seed_empty and after_logs <= before_logs:
            return SkillResult(True, False, evidence + "（树倒了但掉落没进背包）",
                               {"logs_gained": 0, "seed": seed}, code="loot_missing",
                               elapsed=time.time() - t0)
        return SkillResult(False, False, evidence, code="no_world_change", elapsed=time.time() - t0)

    def sk_verify_loot(self, ctx: "Ctx", **kw) -> SkillResult:
        t0 = time.time()
        tree = ctx.data.get("tree") or self._survey_cache.get("best") or {}
        seed = tree.get("lowest") or tree.get("pos")
        base = (ctx.baseline or {}).get("logs", 0)
        now, items = self.log_count()
        gained = now - base
        seed_empty = (not seed) or (not self.is_log(seed))
        ev = "原木 %d→%d（+%d），目标格 %s" % (base, now, gained, "已空" if seed_empty else "仍是原木")
        ok = gained >= 1 and seed_empty
        return SkillResult(ok, ok, ev, {"logs": now, "gained": gained, "items": items},
                           elapsed=time.time() - t0)

    def sk_goto(self, ctx: "Ctx", pos: Any = None, tol: float = 2.0, **kw) -> SkillResult:
        p = _as_pos(pos)
        if not p:
            if str(pos) == "home" and self.memory.get("home"):
                p = tuple(self.memory["home"])
            else:
                return SkillResult(False, False, "goto 缺 pos", code="bad_args")
        return self.goto(p, tol=tol)

    def sk_follow(self, ctx: "Ctx", name: str = "", **kw) -> SkillResult:
        if not name:
            return SkillResult(False, False, "follow 缺玩家名", code="bad_args")
        st = self.state()
        players = [e for e in (st.get("entities") or [])
                   if str(e.get("name", "")).lower() == name.lower()]
        if not players:
            return SkillResult(False, False, "32 格内没有玩家 %r" % name, code="no_player")
        self.bus.op({"op": "follow", "name": name})
        time.sleep(1.2)
        st = self.state()
        path = st.get("path") or {}
        ok = path.get("mode") == "follow" or bool(path.get("active"))
        return SkillResult(ok, ok, "跟随 %s %s" % (name, "已开始" if ok else "没起来"),
                           code="" if ok else "follow_failed")

    def sk_eat(self, ctx: "Ctx", **kw) -> SkillResult:
        st = self.state()
        food = st.get("food")
        if food is not None and int(food) >= 18:
            return SkillResult(True, True, "饱食 %s/20，不用吃" % food)
        inv = self.bus.inventory()
        foods = [s.get("item") for s in (inv.get("slots") or []) if s.get("item") and
                 any(k in s["item"].lower() for k in ("bread", "beef", "porkchop", "chicken",
                                                      "apple", "carrot", "potato", "mutton",
                                                      "cod", "salmon", "cookie", "melon"))]
        if not foods:
            return SkillResult(False, False, "背包没有食物", code="no_food")
        return SkillResult(False, False, "有食物 %s，但 mod 还没有 eat op（不假装吃了）" % foods[:2],
                           code="no_eat_op")

    def sk_observe(self, ctx: "Ctx", **kw) -> SkillResult:
        st = self.state()
        return SkillResult(True, True, "感知完成：hp=%s 位置=%s" % (
            st.get("health"), [int(v) for v in st["pos"]]), {"state": st})

    def sk_retreat(self, ctx: "Ctx", distance: int = 12, **kw) -> SkillResult:
        """纯规则撤退：朝最近敌对怪的反方向走。撤退期间屏蔽打断（否则原地抖）。"""
        import snapshot as S
        t0 = time.time()
        st = self.state()
        p = st["pos"]
        hostile = []
        for e in st.get("entities") or []:
            cap = S.classify(str(e.get("name") or e.get("type") or ""))
            if cap["hostile"]:
                d = math.dist((p[0], p[2]), (e["pos"][0], e["pos"][2]))
                hostile.append((d, e))
        if not hostile:
            return SkillResult(True, True, "周围没有敌对怪", elapsed=time.time() - t0)
        d0, e = min(hostile, key=lambda t: t[0])
        vx, vz = p[0] - e["pos"][0], p[2] - e["pos"][2]
        n = math.hypot(vx, vz) or 1.0
        target = [p[0] + vx / n * distance, p[1], p[2] + vz / n * distance]
        cell = self.stand_cell(target)
        for r in (2, 4, 6):
            if cell:
                break
            for dx in (-r, 0, r):
                for dz in (-r, 0, r):
                    cell = self.stand_cell((target[0] + dx, target[1], target[2] + dz))
                    if cell:
                        break
                if cell:
                    break
        if not cell:
            return SkillResult(False, False, "找不到能站的撤退点", code="no_stand")
        self._mask_interrupt = True
        try:
            res = self.goto(cell, tol=3.0, timeout=45)
        finally:
            self._mask_interrupt = False
        st2 = self.state()
        p2 = st2["pos"]
        d1 = math.dist((p2[0], p2[2]), (e["pos"][0], e["pos"][2]))
        ok = d1 > d0 + 1.0
        return SkillResult(ok, ok, "后退 %.0f→%.0f 格（%s）" % (d0, d1, res.evidence[:40]),
                           {"dist": d1}, elapsed=time.time() - t0)

    # ── subgoal loop ────────────────────────────────────────────────────────
    SKILLS = {
        "survey_tree": sk_survey_tree, "fell_tree": sk_fell_tree,
        "verify_loot": sk_verify_loot, "goto": sk_goto,
        "follow": sk_follow, "eat": sk_eat, "observe": sk_observe,
        "retreat": sk_retreat,
    }

    def _fix(self, sg: C.SubGoal, res: SkillResult) -> None:
        """规则化局部修正：只改参数/重发，不花 LLM。"""
        self.bus.stop_path()
        if sg.skill == "fell_tree":
            try:
                self.bus.op({"op": "chop_tree", "cancel": True})
            except BusError:
                pass
            # 等 mod 把上一个 chop 任务真正收掉，否则重发会被拒
            deadline = time.time() + 6
            while time.time() < deadline:
                cs = self.chop()
                if not cs.get("active"):
                    break
                time.sleep(0.5)
            tree = self._survey_cache.get("best") or {}
            alt = tree.get("lowest") or tree.get("pos")
            if alt:
                sg.args["pos"] = list(alt)
        elif sg.skill == "goto":
            p = _as_pos(sg.args.get("pos"))
            if p:
                cell = self.stand_cell(p)
                if cell:
                    sg.args["pos"] = list(cell)
        time.sleep(1.0)

    def _run_subgoal(self, sg: C.SubGoal, ctx: "Ctx") -> SkillResult:
        fn = self.SKILLS.get(sg.skill)
        if not fn:
            return SkillResult(False, False, "没有技能 %s" % sg.skill, code="unknown_skill")
        last = SkillResult(False, False, "未执行")
        for attempt in range(1, self.max_rounds + 1):
            self.emit("skill", "[%s] 第%d轮 %s %s" % (sg.skill, attempt, sg.args, sg.why))
            try:
                res = fn(self, ctx, **sg.args)
            except ProtectedViolation as e:
                self.bus.stop_path()
                return SkillResult(False, False, str(e), code="protected_lost")
            last = res
            ctx.rounds += 1
            ctx.trace.append((sg.skill, attempt, res.ok, res.verified, res.evidence[:80]))
            if res.ok and res.verified:
                return res
            if res.stalled:
                return res
            if res.code in ("bad_args", "unknown_skill", "no_seed", "no_stand", "seed_gone"):
                return res  # 参数层面修不了，交回大脑重规划
            self.emit("retry", "[%s] %s → 修正后重试" % (sg.skill, res.evidence[:100]))
            self._fix(sg, res)
        return last

    def verify_contract(self, c: C.Contract, ctx: "Ctx") -> Tuple[bool, str]:
        spec = c.success_spec or {}
        kind = spec.get("kind")
        if kind == "chop":
            now, _ = self.log_count()
            base = (ctx.baseline or {}).get("logs", 0)
            tree = ctx.data.get("tree") or {}
            seed = tree.get("lowest") or tree.get("pos")
            seed_gone = (not seed) or (not self.is_log(seed))
            ok = (now - base) >= int(spec.get("min_logs", 1)) and seed_gone
            return ok, "世界真相: 原木 %d→%d, 目标树 %s" % (base, now, "已倒" if seed_gone else "未倒")
        if kind == "goto":
            p = _as_pos(spec.get("pos"))
            if not p:
                return False, "判据缺坐标（世界真相无法复核）"
            st = self.state()
            d = math.dist((st["pos"][0], st["pos"][2]), (p[0], p[2]))
            return d <= float(spec.get("tol") or 2.5), "世界真相: 距目标 %.1f 格" % d
        if kind == "follow":
            name = str(spec.get("name") or "")
            st = self.state()
            pl = [e for e in (st.get("entities") or [])
                  if str(e.get("name", "")).lower() == name.lower()]
            if not name or not pl:
                return False, "世界真相: 32 格内没有玩家 %r，不算跟上" % name
            d = math.dist((st["pos"][0], st["pos"][2]), (pl[0]["pos"][0], pl[0]["pos"][2]))
            return d <= 16, "世界真相: 距 %s %.1f 格" % (name, d)
        if kind == "place":
            p = _as_pos(spec.get("pos"))
            if not p:
                return False, "place 判据缺坐标"
            name = self.block_name(p)
            return name not in ("Air", "Cave Air", ""), "世界真相: %s 现在是 %s" % (p, name)
        return all(t[2] and t[3] for t in ctx.trace), "子目标全部通过"

    def run(self, c: C.Contract) -> ExecResult:
        ctx = Ctx()
        ctx.baseline = {"logs": self.log_count()[0], "chop": self.chop()}
        self.guard.clear()
        self.emit("plan", "契约 %s 策略 %s" % (c.task_line(), c.policy.text()))

        for sg in c.subgoals:
            res = self._run_subgoal(sg, ctx)
            if not (res.ok and res.verified):
                summary = "✗ %s 未完成: %s" % (sg.skill, res.evidence or res.code)
                return ExecResult(False, False, summary[:790], res.evidence,
                                  rounds=ctx.rounds, stalled=res.stalled,
                                  failed_skill=sg.skill, data=res.data)
        ok, ev = self.verify_contract(c, ctx)
        summary = "%s %s | %s" % ("✓" if ok else "✗", c.goal[:40], ev)
        return ExecResult(bool(ok), bool(ok), summary[:790], ev, rounds=ctx.rounds,
                          data={"trace": ctx.trace, "tree": ctx.data.get("tree")})


@dataclass
class Ctx:
    baseline: Dict[str, Any] = field(default_factory=dict)
    data: Dict[str, Any] = field(default_factory=dict)
    rounds: int = 0
    trace: List[Tuple[str, int, bool, bool, str]] = field(default_factory=list)


def norm_log(name: str) -> Optional[str]:
    n = (name or "").lower()
    if not n:
        return None
    if n.endswith(" log") or n.endswith(" wood") or n.endswith(" stem") or \
            n.endswith(" hyphae") or ("log" in n and "leaves" not in n and "planks" not in n):
        return n
    return None


def _as_pos(v: Any) -> Optional[Pos]:
    if isinstance(v, (list, tuple)) and len(v) == 3:
        try:
            return (int(float(v[0])), int(float(v[1])), int(float(v[2])))
        except Exception:
            return None
    return None
