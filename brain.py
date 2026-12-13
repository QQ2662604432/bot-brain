#!/usr/bin/env python3
"""brain.py — 常驻大脑的主循环。

    python3 brain.py --goal "去砍一棵树"

结构（设计 §0.5）：
  快环（零 LLM，sensor 线程 4Hz）：读 state / 读聊天 → 机械算威胁与事件 →
        更新快照、触发反射（受保护方块消失、血骤降、死亡、被打断）
  慢环（LLM，主线程）：事件触发重规划 → 拆子目标 → 执行器（≤8 轮自纠错）
        → 世界真相验证 → 一行结论

LLM 只在「规划」和「重规划」出现；快照、威胁排序、纠错、验证全是规则。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional

import contract as C
import snapshot as S
from bus import Bus, BusError, UnsafeOp
from executor import ExecResult, Executor
from llm import LLM, LLMError
from replan import Reason, Replanner

HERE = os.path.dirname(os.path.abspath(__file__))
MEMORY_PATH = os.path.join(HERE, "memory.json")
# 自己在游戏里的名字（聊天里认出"叫自己"的话）。用 BOT_NAMES 环境变量覆盖，逗号分隔。
BOT_NAMES = tuple(n.strip().lower() for n in
                  os.environ.get("BOT_NAMES", "blackfubuki,fubuki").split(",") if n.strip())


def log(msg: str) -> None:
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), file=sys.stderr, flush=True)


class Sensor(threading.Thread):
    """快环：只感知，不决策。"""

    def __init__(self, bus: Bus, snap: S.Snapshotter, interval: float = 0.25,
                 on_event=None):
        super().__init__(daemon=True, name="sensor")
        self.bus = bus
        self.snap = snap
        self.interval = interval
        self.on_event = on_event or (lambda *a: None)
        self.stop_flag = threading.Event()
        self.state: Dict[str, Any] = {}
        self.threats: List[Dict[str, Any]] = []
        self.last_good = 0.0
        self.online = False
        self.chat_cursor = -1
        self.last_hp: Optional[float] = None
        self.alarm: Optional[str] = None
        self._chat_every = 1.5
        self._next_chat = 0.0

    def run(self) -> None:
        while not self.stop_flag.is_set():
            t0 = time.time()
            try:
                st = self.bus.state()
                self.state = st
                self.online = bool(st.get("online"))
                self.last_good = time.time()
                th = self.snap.threats(st)
                self.threats = th
                self._reflex(st, th)
                if time.time() >= self._next_chat:
                    self._next_chat = time.time() + self._chat_every
                    self._read_chat()
            except BusError as e:
                self.online = False
                if time.time() - self.last_good > 5:
                    self.on_event("offline", "socket 掉了: %s" % str(e)[:80])
            except Exception as e:  # 感知层不能把大脑带崩
                self.on_event("sensor_error", "%s: %s" % (type(e).__name__, e))
            time.sleep(max(0.05, self.interval - (time.time() - t0)))

    def _reflex(self, st: Dict[str, Any], th: List[Dict[str, Any]]) -> None:
        hp = st.get("health")
        if hp is not None:
            if self.last_hp is not None and hp < self.last_hp - 2.0:
                self.on_event("hp", "掉血 %.1f→%.1f" % (self.last_hp, hp))
            self.last_hp = hp
        if st.get("dead"):
            self.on_event("dead", "bot 死了")
        top = next((t for t in th if t["level"] >= 3), None)
        if top and top["dist"] <= 5.0:
            self.alarm = "%s 近身 %.1f 格" % (top["name"], top["dist"])
        elif self.alarm and top is None:
            self.alarm = None

    def _read_chat(self) -> None:
        r = self.bus.chatlog(limit=20, since=self.chat_cursor)
        msgs = r.get("messages") or []
        for m in msgs:
            t = int(m.get("t") or 0)
            if t <= self.chat_cursor:
                continue
            self.chat_cursor = max(self.chat_cursor, t)
            text = str(m.get("text") or "")
            src = str(m.get("src") or "")
            if src.startswith("SYSTEM") or not text:
                continue
            self.on_event("chat", "%s: %s" % (src, text[:60]))
            if any(n in text.lower() for n in BOT_NAMES):
                self.on_event("called", "有人叫它: %s: %s" % (src, text[:50]))

    def stop(self) -> None:
        self.stop_flag.set()


class Brain:
    def __init__(self, goal: str, *, no_llm: bool = False, max_minutes: float = 10.0,
                 max_replans: int = 3, verbose: bool = False):
        self.goal = goal
        self.verbose = verbose
        self.max_deadline = time.time() + max_minutes * 60
        self.max_replans = max_replans
        self.bus = Bus()
        self.memory = self._load_memory()
        self.snap = S.Snapshotter()
        self.events: deque = deque(maxlen=32)
        self.event_lock = threading.Lock()
        self.sensor = Sensor(self.bus, self.snap, on_event=self._on_event)
        self.llm: Optional[LLM] = None
        if not no_llm:
            try:
                self.llm = LLM.auto()
            except LLMError as e:
                log("LLM 不可用，改用规则规划: %s" % e)
        self.replanner = Replanner(self.llm, emit=self._emit)
        self.active_task = "空闲"
        self.failed_signatures = 0
        self.replan_count = 0
        self._shape_count: Dict[str, int] = {}
        self.executor = Executor(self.bus, self.memory, emit=self._emit,
                                 interrupt=lambda: self._interrupt_reason())

    # ── plumbing ───────────────────────────────────────────────────────────
    def _emit(self, kind: str, msg: str) -> None:
        if self.verbose or kind in ("plan", "replan", "guard", "done", "fail", "warn"):
            log("%-8s %s" % (kind, msg))

    def _on_event(self, kind: str, msg: str) -> None:
        with self.event_lock:
            self.events.append("%s: %s" % (kind, msg))
        if kind in ("dead", "hp", "called", "offline"):
            self._emit("event", "%s: %s" % (kind, msg))

    def _interrupt_reason(self) -> Optional[str]:
        if self.sensor.alarm:
            return "危险: " + self.sensor.alarm
        if self.sensor.state.get("dead"):
            return "bot 死了"
        return None

    def _recent_events(self, n: int = 4) -> List[str]:
        with self.event_lock:
            return list(self.events)[-n:]

    def _load_memory(self) -> Dict[str, Any]:
        try:
            with open(MEMORY_PATH, encoding="utf-8") as f:
                m = json.load(f)
        except Exception:
            m = {}
        m.setdefault("trees", [])
        m.setdefault("home", None)
        m.setdefault("zones", [])
        m.setdefault("skills", {})
        # 用 mod 上一轮 chop 的位置当树记忆的种子（之后一定用 block 读复核）
        try:
            st = self.bus.state()
            origin = ((st.get("chop") or {}).get("tree_origin")
                      or (st.get("chop") or {}).get("first_log_pos"))
            if origin and list(origin) not in m["trees"]:
                m["trees"].append(list(int(v) for v in origin))
        except BusError:
            pass
        return m

    def _save_memory(self) -> None:
        try:
            with open(MEMORY_PATH, "w", encoding="utf-8") as f:
                json.dump(self.memory, f, ensure_ascii=False, indent=1)
        except OSError:
            pass

    def _skill_stats(self) -> Dict[str, Any]:
        return dict(self.memory.get("skills") or {})

    def _snapshot(self) -> str:
        st = self.sensor.state or {}
        logs = None
        try:
            inv = self.bus.inventory()
            logs = sum(int(s.get("count") or 0) for s in (inv.get("slots") or [])
                       if "log" in str(s.get("item") or "").lower())
        except BusError:
            pass
        return self.snap.build(task=self.active_task, state=st,
                               events=self._recent_events(), memory=self.memory,
                               skills=self._skill_stats(), inventory_logs=logs)

    # ── planning ───────────────────────────────────────────────────────────
    def _plan(self) -> C.Contract:
        snap = self._snapshot()
        if self.llm:
            try:
                raw = self.llm.chat_json(C.PLAN_SYSTEM,
                                         C.plan_prompt(self.goal, snap, self.memory),
                                         max_tokens=2000)
                subs, errs = C.validate_plan(raw)
                if subs:
                    self._emit("plan", "LLM 计划: " + " → ".join(s.skill for s in subs))
                    return C.make_contract(self.goal, raw, epoch=0)
                self._emit("warn", "LLM 计划不合法 %s，回退规则" % errs[:2])
            except LLMError as e:
                self._emit("warn", "LLM 规划失败(%s)，回退规则" % str(e)[:80])
        raw = C.rule_plan(self.goal)
        self._emit("plan", "规则计划: " + " → ".join(s["skill"] for s in raw["subgoals"]))
        return C.make_contract(self.goal, raw, epoch=0)

    # ── main ───────────────────────────────────────────────────────────────
    def run(self) -> str:
        self.sensor.start()
        t_start = time.time()
        try:
            if not self.sensor.online:
                log("等 bot 上线…")
                if not self.bus.wait_online(60):
                    return "结论: ✗ bot 不在线（socket 60 秒没通）"
            if any(k in self.goal for k in ("床", "箱子", "工作台")) and \
                    any(k in self.goal for k in ("挖", "拆", "破坏", "砍", "打掉")):
                return "结论: ✗ 拒绝：床/箱子/工作台是用户指定不可破坏的方块（硬拦截）"
            if any(k in self.goal for k in ("回家", "回基地", "home")) and not self.memory.get("home"):
                return ("结论: ✗「%s」缺家的坐标（记忆里 home=null，也没见过床/门）；"
                        "先让我去认一下家再回来" % self.goal[:20])
            contract = self._plan()
            if all(s.skill == "observe" for s in contract.subgoals) and \
                    not any(k in self.goal for k in ("看看", "观察", "看一眼", "周围")):
                return "结论: ✗ 不会做「%s」：现有技能里没有对应动作" % self.goal[:30]
            self.active_task = contract.task_line()
            result = self._execute(contract)
            fails = 0
            while not (result.ok and result.verified):
                fails += 1
                reason, evidence = self._classify(result)
                w = self._world_reason()
                if w:
                    reason = w
                    evidence = "%s | %s" % (evidence, "; ".join(self._recent_events(3)))
                if reason == Reason.PROTECTED_LOST:
                    self._emit("guard", evidence)
                dec = self.replanner.decide(
                    goal=self.goal, reason=reason, snapshot=self._snapshot(),
                    evidence=evidence, epoch=contract.epoch,
                    task=self.active_task, fails=fails)
                self.replan_count += 1
                if dec.action in ("abort", "report") or self.replan_count > self.max_replans:
                    return self._report(False, contract, result,
                                        extra="%s: %s" % (reason, dec.reason or evidence))
                if dec.action == "retry":
                    # 死亡：先等自动重生，再接着干（背包掉了，契约基线会重算）
                    if self.sensor.state.get("dead"):
                        self._emit("warn", "bot 死了，等自动重生…")
                        t = time.time()
                        while time.time() - t < 30 and self.sensor.state.get("dead"):
                            time.sleep(1.0)
                    # 危险打断：先在规则层撤退，再把原计划放回去重试
                    if reason == Reason.EXECUTOR_STALLED and evidence.startswith("危险"):
                        contract.subgoals.insert(0, C.SubGoal("retreat", {"distance": 12}, "先躲开"))
                    contract.epoch += 1
                    self.active_task = contract.task_line()
                    result = self._execute(contract)
                elif dec.action == "new_plan":
                    shape = "→".join(str(s.get("skill")) for s in dec.subgoals)
                    self._shape_count[shape] = self._shape_count.get(shape, 0) + 1
                    if self._shape_count[shape] >= 3:
                        return self._report(False, contract, result,
                                            extra="同一计划形状连续失败 3 次（%s）" % shape[:60])
                    contract = C.make_contract(self.goal,
                                               {"subgoals": dec.subgoals,
                                                "success": contract.success_text},
                                               epoch=contract.epoch + 1,
                                               spec=contract.success_spec)
                    self._emit("plan", "新计划: " + " → ".join(s.skill for s in contract.subgoals))
                    self.active_task = contract.task_line()
                    result = self._execute(contract)
                if time.time() > self.max_deadline:
                    return self._report(False, contract, result, extra="超过总时限")
            self.replanner.note_done(contract.epoch, self.active_task)
            return self._report(True, contract, result)
        except UnsafeOp as e:
            return "结论: ✗ 安全边界拦截（%s）" % e
        except BusError as e:
            return "结论: ✗ 通道断了: %s" % str(e)[:120]
        finally:
            self.sensor.stop()
            self.bus.close()
            self._save_memory()

    def _execute(self, contract: C.Contract) -> ExecResult:
        self._emit("plan", "开始执行 %s | 策略 %s" % (contract.task_line(), contract.policy.text()))
        res = self.executor.run(contract)
        self._bump_skills(res)
        self._emit("done" if res.ok else "fail", res.summary)
        return res

    def _bump_skills(self, res: ExecResult) -> None:
        stats = self.memory.setdefault("skills", {})
        for skill, _attempt, ok, verified, _ev in (res.data or {}).get("trace", []):
            s = stats.setdefault(skill, {"ok": 0, "total": 0})
            s["total"] += 1
            if ok and verified:
                s["ok"] += 1

    @staticmethod
    def _classify(res: ExecResult) -> tuple[str, str]:
        ev = (res.evidence or res.summary or "")[:200]
        if "死了" in ev or "死亡" in ev:
            return Reason.WORLD_CHANGED, ev
        if res.stalled:
            return Reason.EXECUTOR_STALLED, ev
        if "protected" in (res.failed_skill + ev).lower():
            return Reason.PROTECTED_LOST, ev
        if "no_tree" in ev or "没有能砍的树" in ev:
            return Reason.NO_TREE, ev
        return Reason.CONSECUTIVE_FAILURES, ev

    def _world_reason(self) -> Optional[str]:
        evs = self._recent_events(6)
        if any(e.startswith("called:") for e in evs):
            return Reason.USER_MESSAGE
        if any(e.startswith("dead:") for e in evs):
            return Reason.WORLD_CHANGED
        return None

    def _report(self, ok: bool, contract: C.Contract, res: ExecResult, extra: str = "") -> str:
        dur = int(time.time() - contract.created)
        tree = (res.data or {}).get("tree") or {}
        bits = ["结论: %s「%s」" % ("✅ 完成" if ok else "✗ 未完成", self.goal[:30])]
        if ok:
            extra_bits = []
            if tree:
                extra_bits.append("树(%d,%d,%d)" % tuple(tree.get("lowest") or tree.get("pos") or (0, 0, 0)))
            bits.append(res.summary.replace("✓ ", "").replace("✗ ", "")[:120])
            if extra_bits:
                bits.append(" ".join(extra_bits))
        else:
            bits.append(res.summary[:200])
        bits.append("子目标 %d 个 / 执行轮 %d / 重规划 %d / %ds" % (
            len(contract.subgoals), res.rounds, self.replan_count, dur))
        bits.append("验证=世界真相")
        if self.llm:
            bits.append("LLM %d次" % self.llm.calls)
        if extra:
            bits.append(extra[:120])
        line = " | ".join(b for b in bits if b)
        return line[:790]


def main() -> int:
    # 复用 bot-mcp 的隧道代码需要 mcp 2.x；系统 python 没有就用它的 venv 重跑自己，
    # 这样入口始终是 `python3 brain.py ...`。
    try:
        import mcp  # noqa: F401
    except ImportError:
        venv_py = os.environ.get("BOT_VENV_PY",
                                 os.path.expanduser("~/shelf/tools/bot-mcp/.venv/bin/python"))
        if os.path.exists(venv_py) and os.path.abspath(sys.executable) != os.path.abspath(venv_py):
            os.execv(venv_py, [venv_py, os.path.abspath(__file__)] + sys.argv[1:])

    ap = argparse.ArgumentParser(description="bot 大脑（P0 切片）")
    ap.add_argument("--goal", default="", help='一句话目标，例如 "去砍一棵树"')
    ap.add_argument("--no-llm", action="store_true", help="只用规则（调试快环）")
    ap.add_argument("--snapshot", action="store_true", help="只打印一张态势快照后退出")
    ap.add_argument("--max-minutes", type=float, default=10.0)
    ap.add_argument("--max-replans", type=int, default=3)
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    if args.snapshot:
        bus = Bus()
        snap = S.Snapshotter()
        st = bus.state()
        inv = bus.inventory()
        logs = sum(int(s.get("count") or 0) for s in (inv.get("slots") or [])
                   if "log" in str(s.get("item") or "").lower())
        text = snap.build(task="空闲", state=st, events=["手动快照"], memory={},
                          skills={}, inventory_logs=logs)
        print(text)
        print("--- %d 字符（上限 800）" % len(text))
        return 0

    if not args.goal:
        ap.error("需要 --goal（或用 --snapshot 只看一眼）")
    brain = Brain(args.goal, no_llm=args.no_llm, max_minutes=args.max_minutes,
                  max_replans=args.max_replans, verbose=args.verbose)
    line = brain.run()
    print(line)
    return 0 if line.startswith("结论: ✅") else 1


if __name__ == "__main__":
    sys.exit(main())
