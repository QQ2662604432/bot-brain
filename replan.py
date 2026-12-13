#!/usr/bin/env python3
"""replan.py — 规则化重规划。

触发原因（至少这五种）：
  TASK_DONE            契约成功判据通过
  EXECUTOR_STALLED     执行器 12 秒没进展（走路不动 / 砍树没进度）
  CONSECUTIVE_FAILURES 连续失败 2 次（同一子目标）
  WORLD_CHANGED        世界变了：受保护方块消失 / 血量骤降 / 死亡 / 威胁升级
  USER_MESSAGE         有人对 bot 说话

去重签名：reason|goalEpoch|activeTask|失败证据|连败数
同一个卡点第二次出现时不再烧 token —— 交给规则决定（重试或放弃）。
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import contract as C
from llm import LLM, LLMError


class Reason:
    TASK_DONE = "TASK_DONE"
    EXECUTOR_STALLED = "EXECUTOR_STALLED"
    CONSECUTIVE_FAILURES = "CONSECUTIVE_FAILURES"
    WORLD_CHANGED = "WORLD_CHANGED"
    USER_MESSAGE = "USER_MESSAGE"
    NO_TREE = "NO_TREE"
    PROTECTED_LOST = "PROTECTED_LOST"
    BOT_OFFLINE = "BOT_OFFLINE"
    PLAN_INVALID = "PLAN_INVALID"


@dataclass
class Decision:
    action: str                     # retry | new_plan | abort | report
    reason: str = ""
    adjust: Dict[str, Any] = field(default_factory=dict)
    subgoals: List[Dict[str, Any]] = field(default_factory=list)
    source: str = "llm"             # llm | rule | dedupe
    signature: str = ""


class Replanner:
    def __init__(self, llm: Optional[LLM], emit=None, ttl_s: float = 600.0):
        self.llm = llm
        self.emit = emit or (lambda *a, **k: None)
        self.ttl_s = ttl_s
        self.seen: Dict[str, float] = {}
        self.history: List[Tuple[str, str]] = []
        self.calls = 0

    # ── 签名 ────────────────────────────────────────────────────────────────
    @staticmethod
    def signature(reason: str, epoch: int, task: str, evidence: str, fails: int) -> str:
        # epoch 不进签名：每次重试都 +1 会让去重失效；task 里已经有契约身份
        raw = "%s|%s|%s|%s" % (reason, task, (evidence or "")[:160], fails)
        return hashlib.sha1(raw.encode()).hexdigest()[:12]

    def is_duplicate(self, sig: str) -> bool:
        t = self.seen.get(sig)
        if t is None:
            return False
        if time.time() - t > self.ttl_s:
            self.seen.pop(sig, None)
            return False
        return True

    def remember(self, sig: str) -> None:
        self.seen[sig] = time.time()

    def note_done(self, epoch: int, task: str) -> None:
        """TASK_DONE 也是一个重规划触发原因：记一笔签名，允许下一轮任务。"""
        sig = self.signature(Reason.TASK_DONE, epoch, task, "verified", 0)
        self.remember(sig)
        self.history.append((Reason.TASK_DONE, sig))

    # ── 决策 ────────────────────────────────────────────────────────────────
    def decide(self, *, goal: str, reason: str, snapshot: str, evidence: str,
               epoch: int, task: str, fails: int,
               policy: Optional[C.Policy] = None) -> Decision:
        sig = self.signature(reason, epoch, task, evidence, fails)
        if self.is_duplicate(sig):
            d = self._rule(reason, fails, evidence, sig)
            d.source = "dedupe"
            self.emit("replan", "签名重复 %s → 规则决定 %s" % (sig, d.action))
            return d
        self.remember(sig)
        self.history.append((reason, sig))

        if reason == Reason.PROTECTED_LOST:
            return Decision("abort", "受保护方块消失，停下来上报", source="rule", signature=sig)

        if self.llm is None:
            d = self._rule(reason, fails, evidence, sig)
            self.emit("replan", "无 LLM，规则决定 %s" % d.action)
            return d

        prompt = C.replan_prompt(goal, snapshot, evidence, reason, fails)
        try:
            raw = self.llm.chat_json(C.REPLAN_SYSTEM, prompt, max_tokens=2200)
            self.calls += 1
            action = str(raw.get("action") or "").lower()
            if action not in ("retry", "new_plan", "abort", "report"):
                raise LLMError("非法 action %r" % action)
            d = Decision(action=action, reason=str(raw.get("reason") or "")[:120],
                         adjust=raw.get("adjust") or {}, subgoals=raw.get("subgoals") or [],
                         source="llm", signature=sig)
            if action == "new_plan":
                subs, errs = C.validate_plan({"subgoals": d.subgoals})
                if not subs:
                    self.emit("replan", "LLM 新计划不合法(%s)，回退规则" % errs[:2])
                    d = self._rule(reason, fails, evidence, sig)
            self.emit("replan", "LLM 决定 %s: %s" % (d.action, d.reason))
            return d
        except (LLMError, ValueError) as e:
            self.emit("replan", "LLM 重规划失败(%s) → 规则" % str(e)[:80])
            return self._rule(reason, fails, evidence, sig)

    def _rule(self, reason: str, fails: int, evidence: str, sig: str) -> Decision:
        if reason == Reason.WORLD_CHANGED and "受保护" in evidence:
            return Decision("abort", "受保护方块出事，停下", source="rule", signature=sig)
        if reason == Reason.USER_MESSAGE:
            return Decision("report", "有玩家说话，上报", source="rule", signature=sig)
        if fails < 2:
            return Decision("retry", "规则：还有一次重试额度", source="rule", signature=sig)
        return Decision("abort", "规则：连续失败 %d 次，放弃" % fails, source="rule", signature=sig)
