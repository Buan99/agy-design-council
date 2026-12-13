# Design Council & CLI Worker — 阶段 4 演进备忘（Roadmap）

当前版本（**v2.4 / 阶段 3 完成**）已实现：
- 共享零依赖只读内核 `core/`（`policy.py`、`adapters.py`、`runtime.py`、`store.py`）
- 彻底修复验收阶段发现的 B1～B6 及 P1 问题，并由零依赖模拟 CLI 回归测试套（`tests/test_suite.py`）锁住行为
- 两个独立且会话严格隔离的只读 Skill：`design-council` 与 `cli-worker`

以下为**阶段 4（后续按需演进，暂不实施）**的决策备忘：

---

## 1. 按使用频率决定是否将 `cli-worker` 拆分为 `claude-worker` + `gpt-worker`
- **现状**：先以单个 `cli-worker`（`--seat claude|gpt`）运行，减少常驻 Skill 描述与路由歧义。
- **触发拆分条件**：如果日常频繁针对两个模型有完全不同的固定工作流/偏好提示词（例如 Claude 专职长上下文重构审计、Codex 专职算法推导与沙盒只读诊断），可从 `cli-worker/SKILL.md` 裂变为两个薄入口，底层仍共享同一份 `scripts/worker.py` 与 `core/`。

## 2. 独立安全域的「可写 Worker（`core/writable/`）」（需另行专项评审）
若未来确有将“动手改代码 / 跑写测试”委派给外部 CLI 的强需求，严禁通过给 `core/policy.py` 加 `--mode write` 开关实现，必须同时满足以下 **5 条硬准入条件**：
1. **模块级物理隔离**：新增独立包 `core/writable/`，绝不修改 `core/policy.py` 的 `READ_ONLY` 契约；增加单元测试静态检查 `scripts/council.py` 的 import 图，发现引用 `core.writable` 直接失败。
2. **会话命名空间彻底隔离**：可写会话使用独立状态目录（如 `~/.local/state/cli-worker-write/`）与 `policy="workspace-write"` 标签，硬禁止跨权限、跨 Skill `resume`。
3. **独立变更隔离工作目录**：可写任务不得直接在用户主工作区原地乱改，需在独立 git worktree 或隔离副本中执行，且明确认知 **git worktree 是变更管理机制而非 OS 安全沙箱**（无法隔离共享 `.git` 元数据、宿主文件系统与网络）。
4. **仅交付 Diff / Patch，禁止自动合并**：Worker 输出代码变更后仅提供 diff/patch 与验证日志，由主控或用户审阅后显式 apply。
5. **显式人类授权门槛**：每次进入写模式前必须经过用户明确指令确认，不可由自动化流程隐式降级触发。

## 3. 真 CLI 金丝雀验证（`doctor --canary`）
- 当前 `doctor` 仅做版本、flag 存在性与 `resume`/`fork` 语法探测。
- 后续可增加可选的 `--canary` 模式：在临时空目录中真实调用 `claude` / `codex` 跑一次最小探针，实证检验：
  1. `codex exec --sandbox read-only ... resume` 是否真拒绝写入哨兵文件；
  2. `codex -c mcp_servers={}` 是否确实清空用户 `config.toml` 中配置的 MCP；
  3. Claude `stream-json --include-partial-messages` 在当前版本是否推送思考增量，以及 `--wrapup` 在含历史 `tool_use` 会话上的真实成功率。

## 4. 可选的成本汇总与历史清理工具
- 新增 `gc` 子命令清理超过 N 天的历史 `runs/` 目录与超大 `.jsonl` 原始流日志（保留 `.md` 与 `state.json`）。
- 汇总跨轮次累计费用（Claude `total_cost_usd`）与 token 缓存命中率，方便评估何时该新起 Worker 而非继续 `resume`。
