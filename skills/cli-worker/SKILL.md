---
name: cli-worker
description: 将单个独立的只读代码调研、故障排查、安全审计、算法推导或局部方案分析委派给本机 Claude Code CLI 或 Codex CLI（GPT）时使用。当用户说「让 Claude 单独看看这个模块」「叫 GPT / Codex 帮我排查一下这段代码」「接着刚才的 worker 继续追问」时触发。注意：不用于多模型并行对比评审（归 design-council），也不用于续聊 design-council 的评审会话。
---

# 只读单模型 CLI Worker（Claude / Codex）

脚本位置：`~/.gemini/config/plugins/design-council/scripts/worker.py`（与 `design-council` 共享只读内核 `core/`，会话命名空间 `~/.local/state/cli-worker/` 严格隔离）。

## 核心约束
1. **本版仅支持只读（Read-only Only）**：底层 `core/policy.py` 无写模式开关，强制通过 `assert_readonly_argv()` 出口断言（Claude `--tools Read,Glob,Grep --strict-mcp-config --setting-sources user`；Codex `--sandbox read-only -c 'mcp_servers={}' -c 'approval_policy="never"'`）。如需修改代码，由主控 Agent 自行完成或在审阅 Worker 分析后执行。
2. **严格会话隔离**：`cli-worker` 严禁续接 `design-council` 的会话目录，且严禁跨仓库（`cwd` 不同）、跨引擎（`claude` ↔ `gpt`）或跨权限策略续接。
3. **反幻觉铁律**：若 Worker 失败、超时或中断，如实汇报 `state.json` 与 `.err` 报错，绝不编造其结论。

---

## Worker `new` vs `resume` vs `fork` 决策边界（核心规范）

在执行命令前，主控必须按以下边界决定是**新起 Worker（`run`）**、**延用上次 Worker（`resume`）**还是**分叉（`resume --fork`）**：

### 一、硬边界（代码级强制拒绝 `resume`，必须 `run` 新起）
| 场景 | 行为 | 原因 |
| --- | --- | --- |
| 跨 Skill（想续接 `design-council` 会话） | **拒绝** | 评审团追问归 `design-council followup`，防止会话串用 |
| 跨仓库（`cwd` 不同） | **拒绝** | 旧会话记忆属于另一个仓库，直接污染分析 |
| 跨引擎（`claude` ↔ `gpt`） | **拒绝** | 不同 CLI 的会话 ID 互不兼容 |
| 上一轮无有效成功基线（失败/超时） | **拒绝** | 无法确认上下文完整性，必须重新启动 |
| 同分支已有活跃任务正在运行 | **拒绝** | 防止非 fork 并发续写导致会话历史交错 |

### 二、工程语义边界（同一仓库 + 同引擎内如何选）
| 动作 | 适用场景 | 理由 |
| --- | --- | --- |
| **延用（`resume`）** | 1. **同一议题 / 同一模块的连续深挖与追问**（“接着刚才的分析，再看下锁和重试”）<br>2. **补充上下文或纠偏**（“你漏看了 `store.py`，把它也纳入重评”） | 保留已读文件记忆，吃满 Prompt Cache，省冷启动时间与 token |
| **分叉（`resume --fork --branch-name <name>`）** | **基于同一份代码理解，平行试探互斥方向**（“保持现状理解，另开分支看看改用 SQLite 的代价”） | 复用冷启动读取成果，又不污染主线记忆 |
| **新起（`run`）** | 1. **切换到无关议题或无关子系统**（哪怕在同一大仓里）<br>2. **需要独立盲审 / 第二意见 / 客观复验**（防止旧会话自我锚定、替先前结论辩护）<br>3. **工作区代码发生大幅重构或 `git HEAD` 变更**（`worker.py` 会在返回中提示 `git_head_changed: true`，旧缓存代码会导致行数/实现幻觉）<br>4. **会话已连续跑超过 4~5 轮或上下文显著膨胀** | 保持上下文清爽、避免注意力稀释与过期代码幻觉 |

---

## 命令用法

### 1. 新起只读 Worker（`run`）
```bash
python3 ~/.gemini/config/plugins/design-council/scripts/worker.py run \
  --seat claude \
  --cwd <TARGET_REPO_DIR> \
  --model claude-opus-5-5 \
  --effort high \
  --budget standard \
  --prompt-file /tmp/worker_task.txt
```
（委派给 Codex 时用 `--seat gpt --model gpt-6.3-astra --effort high`，也可用 `--prompt "..."` 直接传短任务。）

### 2. 延用上次 Worker（`resume`）
```bash
python3 ~/.gemini/config/plugins/design-council/scripts/worker.py resume \
  --run-dir "$WORKER_RUN_DIR" \
  --prompt-file /tmp/worker_followup.txt
```
- 不传 `--run-dir` 时，自动按 `--cwd`（默认当前目录）查找该仓库最近一次 `cli-worker` 会话；
- 返回 JSON 中若 `"git_head_changed": true`，应提醒用户代码提交已变化，必要时建议新起 Worker。

### 3. 分叉试探（`resume --fork`）
```bash
python3 ~/.gemini/config/plugins/design-council/scripts/worker.py resume \
  --run-dir "$WORKER_RUN_DIR" \
  --fork \
  --branch-name exp-alt \
  --prompt-file /tmp/worker_alt.txt
```
后续可传 `--branch exp-alt` 沿该分叉继续追问（分支不存在或重名直接报错）。

### 4. 查看实时进度与状态（`status`）
```bash
python3 ~/.gemini/config/plugins/design-council/scripts/worker.py status \
  --run-dir "$WORKER_RUN_DIR"
```

---

## 交付格式
将 Worker 的输出整理为简洁的结构化结论反馈给用户（注明使用的模型、耗时、是否延用旧会话、以及 `WORKER_RUN_DIR` 与分支名，方便后续继续追问或决定新起）。
