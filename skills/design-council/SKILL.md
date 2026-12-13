---
name: design-council
description: 遇到架构设计、技术选型、复杂重构或方案拿不准时使用。当用户要求「启动评审团」「多参考几个模型」「让 Claude 和 GPT 一起评」「继续追问刚才的评审模型」时触发。注意：若是对已有评审团会话中的某个模型继续追问（如“追问一下刚才评审里的 Claude”），仍归本 Skill 管辖，不得路由到 cli-worker。
---

# 御三家多模型方案评审团（Design Council v2.4）

脚本位置：`~/.gemini/config/plugins/design-council/scripts/council.py`（基于同插件共享只读内核 `core/`，仅依赖 Python 3 标准库）。

## 路由与边界（与 `cli-worker` 互斥）
- **触发本 Skill**：用户要求**多模型并行独立评审 / 交叉互怼 / 首席仲裁**，或**续聊/分叉既有的评审团会话**（会话归属优先于模型名称）。
- **不触发本 Skill**：用户仅想把单个独立只读任务委派给某一个模型（例如“让 Claude 单独读一下这个模块”）→ 路由到 `cli-worker`。
- 本 Skill 内部严禁调用 `cli-worker` Skill，直接通过 `scripts/council.py` 编排。

## 核心铁律
1. **代码级不可绕过只读策略**：`core/policy.py` 仅暴露 `READ_ONLY` 常量，所有 `run` / `debate` / `followup` / `wrapup` 参数构造必经 `assert_readonly_argv()` 唯一出口断言：
   - Claude 侧强制 `--tools Read,Glob,Grep --strict-mcp-config --setting-sources user`，禁用 `--permission-mode plan`；
   - Codex 侧全生命周期强制 `--sandbox read-only --skip-git-repo-check -c 'mcp_servers={}' -c 'approval_policy="never"'`；
   - **安全边界声明**：以上为 CLI 工具与策略层隔离，不等同于 OS 级容器隔离；对高度机密或不可信仓库请在外部隔离环境运行。
2. **先定立场、中立出题、哈希冻结**：调用外部模型前，必须先将主控独立意见落盘至 `$RUN_DIR/lead_r1.md`；`$RUN_DIR/brief.md` 严禁透露主控方案倾向。脚本记录两者 `sha256`。
3. **严格终态准入与反幻觉**：
   - Claude 必须出现非错终态 `result`；Codex 必须出现 `turn.completed` 且无 `turn.failed`（终态前瞬时重连 `error` 记入 `warnings`）。
   - 仅验证通过才发布正式 `.md`；R1 失败/超时的席位既不提供观点也不参与 R2。绝不允许脑补失败方观点。
4. **全文件重定向零死锁 + 两软一硬超时**：
   - 子进程 `stdin`/`stdout`/`stderr` 全直连文件（零 PIPE），2s 文件尾随增量归约 + 独立 `*.progress.json`；
   - Startup / Idle 仅作软诊断告警（高 effort 纯思考期绝不自动误杀），仅 Hard Cap / 工具活锁触发强杀；`--wrapup` 默认关闭，显式开启且确认本轮已产生进展、旧进程已退出时才允许收敛续接。
   - 宿主建议配合软通知巡检（如 `NotificationTimeoutSeconds=180`），随时用 `council.py status` 查看实时进度。
5. **会话严格隔离**：状态默认存于 `~/.local/state/design-council/runs/`（`0700`）并按仓库哈希索引；禁止跨 Skill / 跨策略 resume；不存在的 `--branch` 或重名 `--branch-name` 直接报错，同分支非 fork 续聊互斥。

---

## 可调参数（默认值可被用户口头指令覆盖）

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--claude-model` | `claude-opus-5-5` | Claude 模型名或别名 |
| `--claude-effort` | `high` | `low` / `medium` / `high` / `xhigh` / `max` |
| `--claude-fallback` | `sonnet` | 回退模型（自动跨轮继承） |
| `--gpt-model` | `gpt-6.3-astra` | Codex 模型名 |
| `--gpt-effort` | `high` | Codex 推理深度 |
| `--gpt-profile` | 空 | Codex v2 profile（全路径透传） |
| `--budget` | `standard` | `quick`(300s) / `standard`(900s) / `deep`(1800s) |
| `--hard-timeout` | 跟随 budget | 独立覆盖硬超时秒数（自动跨轮继承） |
| `--max-tool-calls` | `40` | 单轮工具活锁上限（Codex 仅计白名单工具类型） |
| `--wrapup` | 关闭 | 显式开启 Hard Cap 后的短预算（120s）收敛续接 |
| `DEBATE_MODE` | `auto` | 主控决策：`auto` / `always` / `off` |

---

## 标准五阶段流程

### 阶段零（首次环境自检，可选）
```bash
python3 ~/.gemini/config/plugins/design-council/scripts/council.py doctor
```

### 阶段一：中立简报与主控独立落盘
1. 按需精读与议题直接相关的核心文件。
2. 初始化评审目录：
   ```bash
   python3 ~/.gemini/config/plugins/design-council/scripts/council.py init --cwd <TARGET_REPO_DIR>
   ```
3. 编写中立简报到 `$RUN_DIR/brief.md`（500~900 字，严禁透露主控方案倾向）。
4. 独立落盘主控四段式意见到 `$RUN_DIR/lead_r1.md`。

### 阶段二：第一轮并行只读盲审（Round 1）
```bash
python3 ~/.gemini/config/plugins/design-council/scripts/council.py run \
  --run-dir "$RUN_DIR" \
  --claude-model claude-opus-5-5 \
  --claude-effort high \
  --claude-fallback sonnet \
  --gpt-model gpt-6.3-astra \
  --gpt-effort high \
  --budget standard
```
- 单方失败时可用 `--only claude|gpt` 单独重跑，另一方已验证的 R1 结果与配置自动保留。
- 完成后读取 `$RUN_DIR/state.json`、所有 `status == "ok"` 的 `.md` 与失败方的 `.err`。

### 阶段三：第二轮三方匿名交叉质询（Round 2，可选）
当用户明确要求互怼或第一轮三方存在实质冲突时执行（自动继承 R1 全部配置）：
```bash
python3 ~/.gemini/config/plugins/design-council/scripts/council.py debate \
  --run-dir "$RUN_DIR"
```
- 仅 R1 `status == "ok"` 的席位可进入 R2；对手意见去标识化并以 `<<<OPPONENT_REVIEW>>>` 不可信引用块包裹。
- 主控审阅两方对 `lead_r1.md` 的批评后，将自审结论落盘至 `$RUN_DIR/lead_r2.md`。

### 阶段四：定向追问与命名分叉（Follow-up）
```bash
python3 ~/.gemini/config/plugins/design-council/scripts/council.py followup \
  --run-dir "$RUN_DIR" \
  --target both \
  --prompt-file "$RUN_DIR/prompt_followup_1.txt"
```
- `--target` 可选 `claude` / `gpt` / `both`；
- 加 `--fork --branch-name <name>` 创建隔离分叉；后续通过 `--branch <name>` 沿着该分叉续聊（分支不存在或重名直接报错，绝不污染主线）。

### 阶段五：首席仲裁报告输出格式
严禁机械拼接原始长文，按六段结构输出：
1. **参与阵容与运行状态**（模型、状态、耗时、warnings/cost，失败必如实报告）
2. **三方共识区**
3. **核心分歧对照表**（`争议维度 | 主控 | Claude | GPT`）
4. **交叉质询亮眼交锋**（触发 R2 时，含针对主控方案的有效批评与修正）
5. **首席架构师最终拍板**（结合真实代码给出明确 P0/P1 落地路线）
6. **续聊凭证**（`RUN_DIR`、主线及分叉分支名）
