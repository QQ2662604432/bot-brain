#!/usr/bin/env python3
"""contract.py — 意图契约。

每个任务 = goal + success_criterion（世界真相判据）+ 局部地形策略
（allowBreaking / allowPlace / parkour / maxPlacedBlocks）。
策略是**这份契约自己的**，不翻 Baritone 全局开关——同一时间只影响这一步。

硬拦截方块（用户点名）：床、箱子、工作台。匹配按名字子串，覆盖
"Oak Bed" / "Ender Chest" / "Crafting Table" 这些显示名。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

# 用户明确的硬拦截：绝不允许被挖掉 / 被 Baritone 开路牺牲
HARD_FORBIDDEN = ("bed", "chest", "crafting table", "crafting_table")
# 用户建筑常见家具：不硬拦，但作为"这是建筑不是树"的证据（家具判定）
FURNITURE = ("furnace", "barrel", "shulker box", "door", "torch", "lantern",
             "bookshelf", "anvil", "smoker", "blast furnace", "brewing stand",
             "enchanting table", "stonecutter", "loom", "composter", "campfire")

SKILL_CATALOG: Dict[str, Dict[str, Any]] = {
    "survey_tree": {"args": {"radius": "int=32"},
                    "desc": "扫附近方块找一棵真树（排除家具原木），返回最低原木坐标"},
    "fell_tree": {"args": {"pos": "[x,y,z] 可省", "count": "int=1"},
                  "desc": "走到树旁并砍倒，异步 chop_tree + 轮询进度"},
    "verify_loot": {"args": {},
                    "desc": "用背包原木增量 + 目标格已空 复核掉落是否真进背包"},
    "goto": {"args": {"pos": "[x,y,z]", "tol": "float=2.0"},
             "desc": "走到某处（自动挑可站立格，验证位置）"},
    "follow": {"args": {"name": "玩家名"}, "desc": "跟随玩家"},
    "eat": {"args": {}, "desc": "吃东西（饱食低时；有敌对怪时拒绝）"},
    "craft": {"args": {"item": "名字", "count": "int=1"}, "desc": "合成"},
    "place": {"args": {"pos": "[x,y,z]", "item": "名字"},
              "desc": "放方块（受 allowPlace/maxPlacedBlocks 约束）"},
    "use_block": {"args": {"pos": "[x,y,z]"}, "desc": "右键方块（门/床/箱子）"},
    "retreat": {"args": {"distance": "int=12"}, "desc": "从最近的敌对怪反方向撤开（纯规则）"},
    "observe": {"args": {}, "desc": "只感知，不动"},
}


def norm(name: str) -> str:
    n = (name or "").lower().replace("minecraft:", "")
    return n.replace("_", " ").strip()


def is_protected(name: str) -> bool:
    n = norm(name)
    return any(k in n for k in HARD_FORBIDDEN)


def is_furniture(name: str) -> bool:
    n = norm(name)
    return is_protected(n) or any(k in n for k in FURNITURE)


@dataclass
class Policy:
    allow_breaking: bool = False     # 允许为了开路破坏地形/杂物（不含受保护方块）
    allow_place: bool = False        # 允许放方块（搭桥/垫脚）
    parkour: bool = False            # 允许跑酷
    max_placed_blocks: int = 0
    forbid_breaking: List[str] = field(default_factory=lambda: list(HARD_FORBIDDEN))

    def text(self) -> str:
        return "allowBreaking=%s allowPlace=%s parkour=%s maxPlaced=%d 禁挖=%s" % (
            self.allow_breaking, self.allow_place, self.parkour,
            self.max_placed_blocks, ",".join(self.forbid_breaking))


@dataclass
class SubGoal:
    skill: str
    args: Dict[str, Any] = field(default_factory=dict)
    why: str = ""


@dataclass
class Contract:
    goal: str
    success_text: str
    success_spec: Dict[str, Any]
    policy: Policy
    subgoals: List[SubGoal]
    epoch: int = 0
    task_id: str = ""
    created: float = field(default_factory=time.time)
    deadline_s: float = 900.0
    notes: List[str] = field(default_factory=list)

    def __post_init__(self):
        if not self.task_id:
            self.task_id = "t" + uuid.uuid4().hex[:6]

    def task_line(self) -> str:
        skills = "→".join(s.skill for s in self.subgoals)
        return "%s#%s e%d %s" % (self.goal[:24], self.task_id, self.epoch, skills)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d


# ── 规则兜底：LLM 不可用/输出不合法时也能跑 ──────────────────────────────────
def rule_plan(goal: str) -> Dict[str, Any]:
    g = (goal or "").lower()
    if any(k in g for k in ("砍树", "砍一棵", "木头", "原木", "chop", "wood", "log", "tree")):
        return {"subgoals": [
            {"skill": "survey_tree", "args": {}, "why": "先找到一棵真树"},
            {"skill": "fell_tree", "args": {}, "why": "砍倒它"},
            {"skill": "verify_loot", "args": {}, "why": "确认原木进背包"},
        ], "success": "砍倒至少一棵树，背包原木数量增加，树的位置已无原木"}
    if any(k in g for k in ("回家", "home", "回基地")):
        return {"subgoals": [{"skill": "goto", "args": {"pos": "home"}, "why": "回家"}],
                "success": "走到家附近"}
    if any(k in g for k in ("过来", "跟着", "follow")):
        m = re.search(r"(?:跟着|跟随|follow)\s*([A-Za-z0-9_]{3,16})", goal)
        return {"subgoals": [{"skill": "follow", "args": {"name": m.group(1) if m else ""},
                              "why": "跟随玩家"}], "success": "跟上了玩家"}
    if any(k in g for k in ("吃", "eat", "food")):
        return {"subgoals": [{"skill": "eat", "args": {}, "why": "补饱食度"}],
                "success": "饱食度 >= 18 或背包没有食物"}
    return {"subgoals": [{"skill": "observe", "args": {}, "why": "先观察再决定"}],
            "success": "拿到态势快照"}


def parse_plan(raw: str) -> Dict[str, Any]:
    from llm import extract_json
    plan = extract_json(raw)
    if "subgoals" not in plan and "action" in plan:
        raise ValueError("这是重规划决策，不是计划")
    return plan


def normalize_args(skill: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """LLM 常写成 {"x":..,"y":..,"z":..} 或 "[x,y,z]" 字符串；这里统一成 pos。"""
    a = dict(args or {})
    if "pos" not in a and all(k in a for k in ("x", "y", "z")):
        a["pos"] = [a.pop("x"), a.pop("y"), a.pop("z")]
    p = a.get("pos")
    if isinstance(p, str):
        s = p.strip().strip("[]()")
        parts = [x.strip() for x in s.replace("，", ",").split(",") if x.strip()]
        if len(parts) == 3:
            try:
                a["pos"] = [float(x) for x in parts]
            except ValueError:
                a.pop("pos", None)
        elif p == "home":
            pass
        else:
            a.pop("pos", None)
    return a


def validate_plan(plan: Dict[str, Any]) -> tuple[List[SubGoal], List[str]]:
    errs: List[str] = []
    subs: List[SubGoal] = []
    raw_subs = plan.get("subgoals")
    if not isinstance(raw_subs, list) or not raw_subs:
        errs.append("subgoals 为空")
        return [], errs
    for i, s in enumerate(raw_subs[:6]):
        if not isinstance(s, dict):
            errs.append("子目标 %d 不是对象" % i)
            continue
        skill = str(s.get("skill") or s.get("name") or "").strip()
        if skill not in SKILL_CATALOG:
            errs.append("未知技能 %r" % skill)
            continue
        args = normalize_args(skill, s.get("args") if isinstance(s.get("args"), dict) else {})
        subs.append(SubGoal(skill=skill, args=args, why=str(s.get("why") or "")[:60]))
    if not subs:
        errs.append("没有合法子目标")
    return subs, errs


def success_spec_for(subgoals: List[SubGoal], plan: Dict[str, Any]) -> Dict[str, Any]:
    skills = [s.skill for s in subgoals]
    # 优先级：真正改变世界的那一步当判据，而不是开头的 goto/observe
    if "fell_tree" in skills or "verify_loot" in skills:
        return {"kind": "chop", "min_logs": 1, "min_trees": 1}
    if "place" in skills:
        p = next(s.args for s in subgoals if s.skill == "place")
        return {"kind": "place", "pos": p.get("pos")}
    if "craft" in skills:
        return {"kind": "skills", "skills": skills}
    if "eat" in skills:
        return {"kind": "eat", "min_food": 18}
    if "follow" in skills:
        return {"kind": "follow", "name": next((s.args.get("name") for s in subgoals
                                                if s.skill == "follow"), None)}
    if "goto" in skills:
        return {"kind": "goto", "pos": next((s.args.get("pos") for s in subgoals
                                             if s.skill == "goto"), None), "tol": 2.5}
    return {"kind": "skills", "skills": skills}


def make_contract(goal: str, plan: Dict[str, Any], *, epoch: int = 0,
                  policy: Optional[Policy] = None,
                  spec: Optional[Dict[str, Any]] = None) -> Contract:
    subs, errs = validate_plan(plan)
    if not subs:
        plan = rule_plan(goal)
        subs, errs2 = validate_plan(plan)
        errs += errs2
    tax = str(plan.get("success") or "").strip()
    spec = spec or success_spec_for(subs, plan)
    if not tax:
        tax = {"chop": "背包原木增加且目标树已倒",
               "goto": "到达目标位置附近"}.get(spec.get("kind"), "子目标全部通过世界真相验证")
    c = Contract(goal=goal, success_text=tax, success_spec=spec,
                 policy=policy or Policy(), subgoals=subs, epoch=epoch)
    c.notes.extend(errs)
    return c


# ── LLM 提示词（慢环才用）────────────────────────────────────────────────────
PLAN_SYSTEM = (
    "你是 Minecraft bot 的慢环规划器。只输出一个 JSON 对象，不要解释。"
    "技能只能从给定清单里选；args 只填该技能需要的。"
    "成功判据必须能用世界真相复核（方块/背包/位置），不能写 Baritone 的自我报告。"
    "信息不足（比如没有家的坐标）就不要假装能完成：先用 observe 或直接说做不到。"
)

REPLAN_SYSTEM = (
    "你是 Minecraft bot 的慢环重规划器。只输出一个 JSON 对象，不要解释。"
    "可选 action: retry(原计划重试)/new_plan(换计划)/abort(放弃)/report(上报用户)。"
    "new_plan 时必须给 subgoals；不允许改全局开关；不允许破坏床/箱子/工作台。"
)


def plan_prompt(goal: str, snapshot: str, memory: Dict[str, Any]) -> str:
    cat = "\n".join("- %s: %s 参数 %s" % (k, v["desc"], json.dumps(v["args"], ensure_ascii=False))
                    for k, v in SKILL_CATALOG.items())
    return (
        "目标: %s\n\n可用技能:\n%s\n\n当前态势快照:\n%s\n\n记忆: %s\n\n"
        "把目标拆成 2~4 个子目标（最多 4 步），按顺序执行。坐标一律用 pos:[x,y,z]，"
        "不要写 x/y/z 三个键。返回:\n"
        '{"subgoals":[{"skill":"...","args":{},"why":"..."}],'
        '"success":"用世界真相能验证的成功判据"}'
    ) % (goal, cat, snapshot, json.dumps(memory, ensure_ascii=False)[:300])


def replan_prompt(goal: str, snapshot: str, evidence: str, reason: str,
                  fails: int, snapshot_skills: str = "") -> str:
    cat = "\n".join("- %s(%s)" % (k, ", ".join(v["args"].keys()) or "无参数")
                    for k, v in SKILL_CATALOG.items())
    return (
        "目标: %s\n触发原因: %s（连续失败 %d 次）\n失败证据: %s\n\n"
        "态势快照:\n%s\n技能: %s\n可用技能: %s\n\n"
        "判断下一步。retry 只允许修正参数；new_plan 换子目标（最多 4 步）；abort 放弃。"
        "坐标用 pos:[x,y,z]。返回:\n"
        '{"action":"retry|new_plan|abort","reason":"...",'
        '"adjust":{"skill":"...","args":{}},'
        '"subgoals":[{"skill":"...","args":{}}]}'
    ) % (goal, reason, fails, evidence, snapshot, snapshot_skills, cat)
