# AgentEval

单层轨迹（Trajectory）本地查看、分析与双栏对比工作台。

## 安装（全局可用）

```bash
uv tool install --editable --force .
```

## 快速开始

在终端**任意目录**下直接运行：

```bash
agenteval
```

- 默认自动启动本地工作台（`http://127.0.0.1:8765`）并打开浏览器。
- 默认数据账本固定在 `~/.agenteval`，不受启动时所在目录影响（可通过 `--store-dir` 或 `AGENTEVAL_STORE_DIR` 覆盖）。
- 支持直接在界面中拖放/本地路径导入 UTP v2 JSONL 或 Virgo 会话目录，或使用 CLI 导入：

```bash
agenteval ingest /path/to/virgo-sessions-or-utp.jsonl
agenteval ls
agenteval diff <trajectory_a> <trajectory_b>
```

详细命令与工作台使用说明见 [docs/usage.md](docs/usage.md)。
