# Design Council & CLI Worker Plugin

基于共享零依赖 Python 3 只读内核构建的本地多模型协作插件，提供两个严格隔离的只读 Skill：
- **`design-council`**：主控先定立场，并发调用本地 Claude Code CLI 与 Codex CLI 盲审、可选三方去标识化交叉质询及多轮追问/分叉，输出结构化首席仲裁报告。
- **`cli-worker`**：将单个独立的只读代码调研、故障排查、算法分析或局部审阅任务委派给本机 Claude Code CLI 或 Codex CLI，支持 `run` / `resume` / `fork` 与清晰的续聊边界。

## 运行回归测试（零外部依赖，不消耗真实 API 额度）

```bash
python3 ~/.gemini/config/plugins/design-council/tests/test_suite.py
```

## 环境自检

```bash
python3 ~/.gemini/config/plugins/design-council/scripts/council.py doctor
```

后续阶段 4 演进计划见 [ROADMAP.md](ROADMAP.md)。
