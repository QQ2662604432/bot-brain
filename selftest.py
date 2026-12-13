#!/usr/bin/env python3
"""selftest.py — 不连 bot 的离线自检：快照长度/威胁分档/契约/去重/硬拦截。

    python3 selftest.py
"""
from __future__ import annotations

import json
import random
import sys

import contract as C
import snapshot as S
from replan import Reason, Replanner


def fake_state(n=40, yaw=90.0):
    ents = []
    names = ["Zombie", "Skeleton", "Creeper", "Cow", "Spider", "Pillager", "Happy Ghast"]
    random.seed(7)
    for i in range(n):
        a = random.uniform(0, 6.28)
        d = random.uniform(1, 30)
        dx, dz = d * random.choice([-1, 1]), d * random.uniform(-1, 1)
        name = names[i % len(names)]
        ents.append({"id": i, "type": name, "name": name,
                     "pos": [dx, 64 + random.uniform(-2, 3), dz],
                     "health": 20.0,
                     "los": random.random() > 0.4,
                     "watching": random.random() > 0.5 })
    return {"online": True, "pos": [0.0, 64.0, 0.0], "yaw": yaw, "pitch": 0.0,
            "health": 12.8, "max_health": 20.0, "food": 14, "armor": 7,
            "entities": ents, "day_time": 14000, "sky_light": 0,
            "chop": {"active": False}, "path": {"active": False}}


def test_snapshot():
    snap = S.Snapshotter()
    st = fake_state()
    events = ["<fubuki> 别砍了先回来", "被箭射中 -4", "Skeleton 出现(右后 11.5格)",
              "Zombie 逼近到 4 格", "史莱姆靠近", "下雨了"]
    text = snap.build(task="chop_tree#3 stage=chopping progress=4/6 blocked=null",
                      state=st, events=events,
                      memory={"trees": [[-75, 74, -127], [1, 2, 3]], "home": [-104, 64, -120],
                              "zones": [[-104, 69, -113]]},
                      skills={"fell_tree": {"ok": 8, "total": 10},
                              "goto": {"ok": 4, "total": 5}},
                      inventory_logs=6)
    print("── 快照（%d 字符）──" % len(text))
    print(text)
    assert len(text) <= 800, "快照超过 800 字符: %d" % len(text)
    assert "!" in text and "威胁" in text
    # 无 los/watching 字段时不能崩
    st2 = fake_state(10)
    for e in st2["entities"]:
        e.pop("los", None)
        e.pop("watching", None)
    t2 = snap.build(task="空闲", state=st2, events=[], memory={}, skills={})
    assert "?" in t2 and len(t2) <= 800
    # 空/坏 state 不能崩
    t3 = snap.build(task="空闲", state={"pos": [0, 64, 0]}, events=[], memory={}, skills={})
    print("── 退化快照 ──\n%s" % t3)
    print("snapshot  ✓")


def test_threat_levels():
    assert S.level_of("explode", 3.0, True, True) == 3
    assert S.level_of("ranged", 11.0, True, True) == 3
    assert S.level_of("ranged", 11.0, False, False) == 1
    assert S.level_of("melee", 5.0, True, None) == 2
    assert S.level_of("passive", 2.0, True, True) == 0
    assert S.bearing(0, 3, 0) == "正前"
    assert S.bearing(0, -3, 0) == "后"
    print("threat    ✓")


def test_contract():
    for name in ("Oak Bed", "Ender Chest", "Crafting Table", "minecraft:white_bed"):
        assert C.is_protected(name), name
    for name in ("Oak Log", "Grass Block", "Boat", "Furnace"):
        assert not C.is_protected(name), name
    plan = C.rule_plan("去砍一棵树")
    c = C.make_contract("去砍一棵树", plan)
    assert [s.skill for s in c.subgoals] == ["survey_tree", "fell_tree", "verify_loot"]
    assert c.success_spec["kind"] == "chop"
    assert c.policy.allow_breaking is False and c.policy.max_placed_blocks == 0
    # 非法技能会被丢掉
    subs, errs = C.validate_plan({"subgoals": [{"skill": "tp_to_spawn"}]})
    assert not subs and errs
    print("contract  ✓", c.task_line(), "|", c.policy.text())


def test_replan():
    r = Replanner(None)
    s1 = r.signature(Reason.EXECUTOR_STALLED, 1, "t1", "12 秒没动", 1)
    r.remember(s1)
    assert r.is_duplicate(s1)
    # epoch 不参与签名：同一个卡点换个 epoch 还是同一个签名
    assert r.signature(Reason.EXECUTOR_STALLED, 2, "t1", "12 秒没动", 1) == s1
    # 换了任务 / 证据才算新卡点
    assert not r.is_duplicate(r.signature(Reason.EXECUTOR_STALLED, 1, "t2", "12 秒没动", 1))
    assert not r.is_duplicate(r.signature(Reason.EXECUTOR_STALLED, 1, "t1", "砍树超时", 1))
    d = r.decide(goal="g", reason=Reason.EXECUTOR_STALLED, snapshot="s",
                 evidence="12 秒没动", epoch=1, task="t1", fails=1)
    assert d.source == "dedupe" and d.action == "retry"
    d2 = r.decide(goal="g", reason=Reason.CONSECUTIVE_FAILURES, snapshot="s",
                  evidence="两次没上去", epoch=1, task="t1", fails=2)
    assert d2.action == "abort", d2
    print("replan    ✓ 去重生效，连败 2 次放弃")


def test_guard_names():
    import executor as E
    assert E.norm_log("Oak Log") and E.norm_log("Stripped Birch Wood")
    assert not E.norm_log("Oak Planks") and not E.norm_log("Air")
    print("loot      ✓")


def test_safety():
    from bus import UnsafeOp, assert_safe
    assert_safe({"op": "chat", "text": "你好"})
    assert_safe({"op": "goto", "pos": [1, 2, 3]})
    for bad in ("/tp 0 64 0", "/give @s diamond 64", "/setblock 1 2 3 stone", "/kill @e"):
        try:
            assert_safe({"op": "chat", "text": bad})
            raise AssertionError("没拦住: " + bad)
        except UnsafeOp:
            pass
    try:
        assert_safe({"op": "explode"})
        raise AssertionError("没拦住未知 op")
    except UnsafeOp:
        pass
    print("safety    ✓ tp/give/setblock/kill + 未知 op 全部硬拦截")


if __name__ == "__main__":
    test_snapshot()
    test_threat_levels()
    test_contract()
    test_replan()
    test_guard_names()
    test_safety()
    print("\n全部离线自检通过")
