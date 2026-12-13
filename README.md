# bot-brain — 常驻 bot 大脑（P0 切片）

给一句话，bot 自己感知、规划、执行、验证、重试。不再是"每一步都要外部 Agent 发一条 op"。

```bash
cd ~/shelf/tools/bot-brain
python3 brain.py --goal "去砍一棵树"        # 跑一个任务，最后打印一行结论
python3 brain.py --snapshot                # 只看一张态势快照（不花 LLM）
python3 brain.py --goal "看看周围" --no-llm # 纯规则模式（调试快环）
python3 selftest.py                        # 离线自检：快照长度/分档/契约/去重/硬拦截
python3 tests_retry.py                     # 假 bus：重试 ≤8 轮 + 不信 op 自报
.venv 由 bot-mcp 提供，brain.py 会自动 re-exec 到 ~/shelf/tools/bot-mcp/.venv

# 现场测试（要 bot 在线；直接 import 模块不会 re-exec，用 venv 的 python 跑）
~/shelf/tools/bot-mcp/.venv/bin/python tests_snapshot_live.py   # 真快照 ≤800 且 0 LLM
~/shelf/tools/bot-mcp/.venv/bin/python tests_guard_live.py      # 家具原木硬拦截
~/shelf/tools/bot-mcp/.venv/bin/python probe.py                 # 看了一眼：位置/时间/背包
~/shelf/tools/bot-mcp/.venv/bin/python probe_survey.py          # 看一眼 survey 找到哪棵树
```

依赖：`bot-mcp/server.py` 的 SSH 隧道（`_ensure_tunnel`）与 socket 协议 777。
不重写传输层，`bus.py` 只包了一层长连接 + 线程锁 + 硬拦截。

## 分层与数据流

```
快环（sensor 线程，4Hz，零 LLM）
  state / chatlog → 机械算威胁（方位/距离/视线/盯不盯/逼近）
  → 事件队列（≤32）→ 反射（受保护方块消失 / 血骤降 / 死亡 / 被近身）
        │
        ▼
慢环（主线程，只在重规划时出场）
  快照(≤800字) → LLM 拆子目标 → 契约(goal+判据+局部策略)
  → 执行器（每子目标自纠错 ≤8 轮，每轮用世界真相验证）
  → 成功/失败 → 规则化重规划（签名去重）→ 再来
```

| 文件 | 职责 | 花 LLM？ |
|---|---|---|
| `snapshot.py` | 机械拼态势快照：任务/身体/威胁四档/环境/事件/记忆/技能，≤800 字符 | 否 |
| `contract.py` | 意图契约：goal + success_spec + Policy(allowBreaking/allowPlace/parkour/maxPlacedBlocks)；技能目录；规划/重规划提示词 | 否（只拼提示词） |
| `executor.py` | 分层执行：技能库 + 世界真相验证 + 局部纠错（≤8 轮）+ 硬拦截 | 否 |
| `replan.py` | 触发原因 + 语义签名去重 + LLM 重规划决策（retry/new_plan/abort/report） | 是（重规划时） |
| `brain.py` | 主循环、事件队列、记忆、编排、最后一行结论 | 是（规划/重规划） |
| `bus.py` | 长连接 NDJSON、op 白名单、命令黑名单 | 否 |
| `llm.py` | OpenAI 兼容客户端；配置从 ~/.hermes/config.yaml + .env 读；key 不打印不落盘 | 是 |
| `selftest.py` / `tests_retry.py` / `tests_guard_live.py` / `probe.py` | 自检与现场探针 | 否 |

## 技能（执行器的"手"）

`survey_tree` `fell_tree` `verify_loot` `goto` `follow` `eat` `observe` `retreat`
（`craft` / `place` / `use_block` 在目录里但还没接执行器 —— 见便签）

- `survey_tree`：由近到远扫环（半径 8 的方块扫描，步长 8，最远 32），
  用「有树叶 + 原木成柱 + 附近没有家具」判定真树，排除基地里的装饰原木。
- `fell_tree`：调 mod 的异步 `chop_tree`（**带种子坐标**，不用它自己的"最近原木"搜索，
  否则会去砍屋里那根），轮询 `state.chop`；树干空且背包见原木即收工。
- `verify_loot`：背包原木增量 + 目标格方块已空。
- `goto`：先找可站格（脚/头是空气、脚下有实体、避开受保护方块），再看真实位置是否到位。

## 安全边界（三道硬拦截，不是劝退）

1. **bus 白名单**：只允许 mod 现有的 op；任何 `/` 开头的聊天命中
   `tp/teleport/give/setblock/fill/kill/summon/gamemode/op/...` 直接抛 `UnsafeOp`。
2. **破坏前检查**：床、箱子、工作台（含 Ender Chest / 各种颜色床）——
   树 4 格内有这些就不砍；目标 3 格内有就不靠近；`tree_info` 里出现家具就判"不是树"。
3. **动作期间盯防**：动手前记录附近受保护方块坐标，轮询每一格；
   少一个立刻 `stop_path` + 取消 chop + 上报（`PROTECTED_LOST`，直接 abort）。

局部策略随契约走（`allowBreaking=False` 等），不改 Baritone 全局开关。
`blocksToAvoidBreaking` 只是减速 0.1，不能当保护。

## 配置

- LLM：`BOT_BRAIN_BASE_URL` / `BOT_BRAIN_API_KEY` / `BOT_BRAIN_MODEL`
  （默认 `auto/deepseek-flash`），否则读 `~/.hermes/config.yaml` 的 `model` 段，
  key 缺省时按端点从 `~/.hermes/.env` 的 `HERMES_CUSTOM_<host>_<port>_*_API_KEY` 取。
- socket：`BOT_SOCK`（默认 `/tmp/bot-mcp.sock`）、`BOT_REMOTE_SOCK`、`BOT_SSH_TARGET`。
- 记忆：`memory.json`（树坐标、家、技能成功率）。树坐标每次用前都 `block` 复核，过期自动跳过。

## 已知限制（P0 有意没做）

- 没接 `craft` / `place` / `use_block` / `eat`（mod 没有 eat op，不假装吃）。
- 战斗：没有 attack op，只有 `retreat`（规则撤退）。威胁升级会打断当前动作并重规划。
- 技能库只统计成功率，还没把成功的 op 序列沉淀成宏。
- 多任务排队：一次一个 `--goal`；常驻监听聊天改目标还没接（`brain.py` 里已有事件队列）。
- 快照依赖 mod 新字段（`food/armor/day_time/los/watching`）；缺字段时写 `?` 或省略，不崩。

## 改成你自己的环境

> 项目还在测试阶段，模块划分、op 名和字段都可能变。

| 要改什么 | 怎么改 | 默认 |
|---|---|---|
| LLM 端点 | `BOT_BRAIN_BASE_URL` | 读 `~/.hermes/config.yaml` 的 `model.base_url` |
| LLM key | `BOT_BRAIN_API_KEY` | 读 config / `~/.hermes/.env` |
| LLM 模型 | `BOT_BRAIN_MODEL` | `auto/deepseek-flash` |
| venv | `BOT_VENV_PY` | `~/shelf/tools/bot-mcp/.venv/bin/python` |
| 本地隧道口 | `BOT_SOCK` | `/tmp/bot-mcp.sock` |
| 远程 socket | `BOT_REMOTE_SOCK` | `/tmp/baritone-ctl.sock` |
| SSH 目标 | `BOT_SSH_TARGET` | `YOUR_SSH_HOST`（`~/.ssh/config` 里的别名，**这里填你自己的**） |
| 自己在游戏里的名字 | `BOT_NAMES`（逗号分隔） | `YOUR_ACCOUNT` |

> 仓库里的账号名、机器名、坐标一律是占位符（`YOUR_ACCOUNT` / `YOUR_SSH_HOST` /
> `~/shelf/...`）。跑之前先按上表改成你自己的环境。

### 本地跑（不用 SSH 隧道）

现在 `bus.py` 的 `_open()`（约第 90 行）**无条件**调 `_ensure_tunnel()`，也就是一定要有
bot-mcp 的 SSH 隧道。客户端和大脑都在本机的话，改两处：

1. `bus.py` 的 `_open()` 里跳过 `_ensure_tunnel()`
2. `BOT_SOCK=/tmp/baritone-ctl.sock`（直接指向 mod 的 socket）

这个"本地模式"开关还没做，现在只能手改。

### 依赖

`bus.py` 复用 `~/shelf/tools/bot-mcp/server.py` 的 `_ensure_tunnel`，需要 mcp 2.x（`MCPServer`）。
`brain.py` 发现系统 python 没有 mcp 会自动 re-exec 到 `BOT_VENV_PY` 指的 venv。

