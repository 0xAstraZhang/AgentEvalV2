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

## 工作台截图

以下截图来自本机运行的 AgentEval，展示 Virgo-50 离线示例生成的轨迹。模型响应由脚本提供，工具调用和评分在本机执行。

### 轨迹列表

按分组查看评测结果，勾选任意两条轨迹后即可发起对比。

![轨迹列表显示两个评测分组的六条轨迹，已勾选同题的两条轨迹](docs/screenshots/trajectory-list.png)

### 单条轨迹检视

在执行流中定位失败的 `edit` 调用，查看入参和工具返回的错误。

![轨迹阅读器选中失败的 edit 调用，右侧显示入参和未找到匹配文本的错误](docs/screenshots/trajectory-reader.png)

### 双栏轨迹对比

并排查看同一任务的基线与候选轨迹，对照各自的执行步骤和指标变化。

![双栏对比显示基线失败、候选通过，工具错误从一次降为零次](docs/screenshots/trajectory-compare.png)
