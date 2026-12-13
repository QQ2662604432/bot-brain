#!/usr/bin/env python3
"""snapshot.py — 机械拼态势快照，零 LLM。格式照设计 §2.5，总量 ≤800 字符。

四个机械解释（不花 LLM）：
  方位       bot 的 yaw + 实体相对坐标算夹角（八向）
  距离/速度 相对坐标取模；速度靠两次采样做差（逼近/远离/静止）
  视线      用 mod 升级后 state.entities 里的 los / watching；
            没有这些字段时写 "?"，绝不瞎猜（区分"看到"和"听到"）
  危险度    四档：!! 紧急 / ! 警告 / 普通 / 无害(省略)，排序和裁剪都靠它
"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

LIMIT = 800

# ── 能力分类（不写死单个怪：查表 + 名字线索，新版本加怪也不会全漏）─────────
RANGED_HINTS = ("skeleton", "stray", "bogged", "pillager", "piglin", "evoker",
                "witch", "blaze", "ghast", "shulker", "guardian", "illusioner")
EXPLODE_HINTS = ("creeper", "ghast")
MELEE_HINTS = ("zombie", "husk", "drowned", "spider", "enderman", "vindicator",
               "vex", "silverfish", "endermite", "slime", "magma", "hoglin",
               "zoglin", "warden", "wither", "phantom", "ravager", "piglin brute",
               "zombified", "skeleton")  # 拿剑的骷髅也算近战威胁兜底
HOSTILE_HINTS = RANGED_HINTS + EXPLODE_HINTS + MELEE_HINTS
PASSIVE_HINTS = ("cow", "sheep", "pig", "chicken", "rabbit", "horse", "donkey",
                 "mule", "fox", "cat", "wolf", "parrot", "villager", "trader",
                 "golem", "allay", "bat", "squid", "axolotl", "frog", "turtle",
                 "bee", "panda", "polar bear", "goat", "camel", "armadillo",
                 "sniffer", "happy ghast", "strider", "item", "boat", "minecart",
                 "armor stand", "arrow", "experience", "fishing", "snow golem")

CAP_RADIUS = {"melee": 6.0, "ranged": 16.0, "explode": 8.0}
CAP_NOTE = {"melee": "近战,会绕过来", "ranged": "远程,箭/弩", "explode": "爆炸,会炸方块"}
SECTORS = ["正前", "右前", "右", "右后", "后", "左后", "左", "左前"]


def classify(name: str) -> Dict[str, Any]:
    n = (name or "").lower()
    if any(h in n for h in EXPLODE_HINTS):
        cap = "explode"
    elif any(h in n for h in RANGED_HINTS):
        cap = "ranged"
    elif any(h in n for h in MELEE_HINTS) or any(h in n for h in HOSTILE_HINTS):
        cap = "melee"
    else:
        cap = "passive"
    if cap == "melee" and "spider" in n:
        radius = 8.0
    else:
        radius = CAP_RADIUS.get(cap, 6.0)
    return {"cap": cap, "radius": radius, "note": CAP_NOTE.get(cap, ""),
            "hostile": cap != "passive"}


def bearing(dx: float, dz: float, yaw: float) -> str:
    """bot→实体的朝向相对 bot 的面朝方向。MC：yaw 0=+Z，+yaw 向右转。"""
    ent_yaw = math.degrees(math.atan2(-dx, dz))
    delta = (ent_yaw - yaw + 180.0) % 360.0 - 180.0
    idx = int((delta + 22.5) // 45.0) % 8
    return SECTORS[idx]


def level_of(cap: str, d: float, los: Optional[bool], watching: Optional[bool]) -> int:
    """四档：3=!! 紧急, 2=! 警告, 1=普通, 0=无害。"""
    if cap == "passive":
        return 0
    if cap == "explode" and d <= 4.5 and (watching is not False or los is True):
        return 3
    if cap == "ranged" and d <= 16.0 and watching is True and los is True:
        return 3
    if cap == "melee" and d <= 2.2:
        return 3
    radius = CAP_RADIUS.get(cap, 6.0)
    if d <= radius:
        if cap == "ranged":
            return 2 if (los is True or watching is True) else 1
        return 2
    return 1


class Snapshotter:
    def __init__(self, limit: int = LIMIT):
        self.limit = limit
        self._prev: Dict[Any, Tuple[float, float, float, float]] = {}  # id -> (x,z,ts,dist)

    # ── threats ────────────────────────────────────────────────────────────
    def threats(self, state: Dict[str, Any]) -> List[Dict[str, Any]]:
        try:
            px, py, pz = state["pos"]
        except Exception:
            return []
        yaw = float(state.get("yaw") or 0.0)
        now = time.time()
        out: List[Dict[str, Any]] = []
        for e in state.get("entities") or []:
            name = str(e.get("name") or e.get("type") or "?")
            cap = classify(name)
            try:
                ex, ey, ez = e["pos"]
            except Exception:
                continue
            dx, dz = ex - px, ez - pz
            d = math.sqrt(dx * dx + dz * dz)
            dy = ey - py
            los = e.get("los")
            watching = e.get("watching") if "watching" in e else e.get("in_view")
            los = None if los is None else bool(los)
            watching = None if watching is None else bool(watching)
            # 速度：同一实体两次采样做差
            motion = "?"
            prev = self._prev.get(e.get("id"))
            if prev and now - prev[2] >= 0.25:
                if d < prev[3] - 0.15:
                    motion = "逼近"
                elif d > prev[3] + 0.15:
                    motion = "远离"
                else:
                    motion = "静止"
            self._prev[e.get("id")] = (ex, ez, now, d)
            lvl = level_of(cap["cap"], d, los, watching)
            out.append({
                "name": name, "cap": cap["cap"], "note": cap["note"],
                "pos": (ex, ey, ez), "dist": d, "dy": dy,
                "bearing": bearing(dx, dz, yaw),
                "los": los, "watching": watching, "motion": motion,
                "level": lvl, "health": e.get("health"), "id": e.get("id"),
            })
        out.sort(key=lambda t: (-t["level"], t["dist"]))
        return out

    def threat_line(self, t: Dict[str, Any]) -> str:
        mark = {3: "!!", 2: "!", 1: "  "}.get(t["level"], "  ")
        bits = ["%s %s" % (mark, t["name"][:14]), t["bearing"], "%.1f格" % t["dist"]]
        if t["dy"] > 3:
            bits.append("上空")
        bits.append("视线" + ("通" if t["los"] is True else "挡" if t["los"] is False else "?"))
        if t["watching"] is True:
            bits.append("盯着你")
        elif t["watching"] is False:
            bits.append("没盯你")
        if t["motion"] != "?":
            bits.append(t["motion"])
        if t["note"]:
            bits.append("→ " + t["note"])
        return " ".join(bits)

    # ── environment ────────────────────────────────────────────────────────
    @staticmethod
    def env_line(state: Dict[str, Any]) -> str:
        bits: List[str] = []
        day_time = state.get("day_time", state.get("time"))
        is_night = state.get("is_night")
        if isinstance(day_time, (int, float)):
            dt = float(day_time) % 24000.0
            if is_night is None:
                is_night = 13000 <= dt < 23000
            if is_night:
                remain = (23000 - dt) % 24000
                phase = "夜晚"
            else:
                # 到 13000（天黑）还有多久
                remain = (13000 - dt) % 24000
                phase = "白天"
            bits.append("%s 剩约%d分" % (phase, max(0, int(remain / 1200))))
        elif is_night is not None:
            bits.append("夜晚" if is_night else "白天")
        light = state.get("sky_light")
        if isinstance(light, (int, float)):
            bits.append("亮度%d" % int(light))
        return " ".join(bits) if bits else "?"

    # ── assemble ───────────────────────────────────────────────────────────
    def build(self, *, task: str, state: Dict[str, Any], events: Sequence[str],
              memory: Dict[str, Any], skills: Dict[str, Any],
              inventory_logs: Optional[int] = None) -> str:
        head: List[str] = []
        head.append("任务: " + (task or "空闲"))
        try:
            p = state["pos"]
            hp = state.get("health")
            mx = state.get("max_health")
            body = []
            if hp is not None and mx is not None:
                body.append("hp=%.1f/%.0f" % (float(hp), float(mx)))
            elif hp is not None:
                body.append("hp=%s" % hp)
            food = state.get("food")
            if food is not None:
                body.append("饱食=%s/20" % food)
            armor = state.get("armor")
            if armor is not None:
                body.append("护甲=%s" % armor)
            if inventory_logs is not None:
                body.append("原木=%d" % inventory_logs)
            held = state.get("held")
            if isinstance(held, dict) and held.get("item"):
                body.append("手持=%s×%s" % (held["item"][:16], held.get("count")))
            body.append("位置=%d,%d,%d" % (int(p[0]), int(p[1]), int(p[2])))
            if state.get("dead"):
                body.insert(0, "死亡")
            head.append("身体: " + " ".join(body))
        except Exception:
            head.append("身体: ?")

        threats = self.threats(state)
        shown = [t for t in threats if t["level"] > 0][:6]
        threat_lines = ["威胁(按危险度排序):" ]
        if shown:
            threat_lines += ["  " + self.threat_line(t) for t in shown]
        else:
            near = [t for t in threats if t["dist"] <= 16 and t["cap"] != "passive"]
            threat_lines = ["威胁: 无" + ("（16格内有%s只非敌对）" % len(near) if near else "")]
        env = self.env_line(state)
        ev = " / ".join(str(e)[:40] for e in list(events)[-3:])
        mem = self._memory_line(memory)
        sk = self._skills_line(skills)

        tail: List[str] = []
        if env and env != "?":
            tail.append("环境: " + env)
        if ev:
            tail.append("事件: " + ev)
        if mem:
            tail.append("记忆: " + mem)
        if sk:
            tail.append("技能: " + sk)

        text = self._fit(head, threat_lines, tail)
        return text[:self.limit]

    def _memory_line(self, memory: Dict[str, Any]) -> str:
        bits: List[str] = []
        trees = (memory or {}).get("trees") or []
        if trees:
            t = trees[-1]
            bits.append("树(%d,%d,%d)" % (t[0], t[1], t[2]))
        home = (memory or {}).get("home")
        if home:
            bits.append("家(%d,%d,%d)" % (home[0], home[1], home[2]))
        zones = (memory or {}).get("zones") or []
        if zones:
            bits.append("用户区%d处" % len(zones))
        return " | ".join(bits)

    @staticmethod
    def _skills_line(skills: Dict[str, Any]) -> str:
        bits = []
        for name, s in list((skills or {}).items())[:4]:
            if isinstance(s, dict):
                ok, tot = s.get("ok", 0), s.get("total", 0)
                bits.append("%s(%.1f)" % (name, ok / tot if tot else 0.0))
        return " ".join(bits)

    def _fit(self, head: List[str], threat_lines: List[str], tail: List[str]) -> str:
        # 威胁行是裁剪重点：先砍威胁尾部，再砍事件/记忆/技能
        t = list(threat_lines)
        tail = list(tail)
        for _ in range(12):
            text = "\n".join(head + t + tail)
            if len(text) <= self.limit:
                return text
            if len(t) > 1:
                t.pop()
            elif tail:
                tail.pop()
            elif len(head) > 2:
                head.pop()
            else:
                return text[: self.limit - 1] + "…"
        return "\n".join(head + t + tail)[: self.limit - 1] + "…"


def build(state: Dict[str, Any], **kw) -> str:
    return Snapshotter().build(state=state, **kw)
