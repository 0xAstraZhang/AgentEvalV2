# AgentEval 使用指南

AgentEval 以**单条轨迹（Trajectory）**作为唯一单位，无 Run 或其他打包层级。默认账本固定在 `~/.agenteval`（不受终端当前目录影响，可用 `--store-dir` 或 `AGENTEVAL_STORE_DIR` 覆盖）。

## 1. 一键启动工作台

```bash
# 终端任意目录下直接启动并打开浏览器
agenteval

# 自定义端口或不自动打开浏览器
agenteval --port 8765 --no-open
```

Web 工作台包含三大核心视图：

1. **轨迹列表（Trajectories）**：平铺展示全部轨迹（标题/首条输入、ID、状态、轮数/步数、耗时、Token、错误数、标注、时间），支持全文与 ID/标题检索、多维筛选排序、拖放/本地路径导入、单个或批量删除，以及勾选任意 2 条轨迹一键进入对比。
2. **单轨迹阅读器（Trajectory Reader）**：支持「轨迹流 / 对话视图」切换、快速跳转（最慢 LLM / 最慢工具 / 死循环 / 上下文突增）、System Prompt / Messages / Tool Use / Network 四维检视、LLM Judge 评分校准、标注管理与 Badcase 导出，并可一键发起对比。
3. **双栏轨迹对比（Compare）**：任选两条不同轨迹并排对照，顶部展示关键指标与差值，下方左右两栏各自独立滚动展示轨迹流或对话视图，点击任意步骤即可在右侧就地展开详情检视器与标注。

## 2. 轨迹导入与管理

```bash
# 导入 Virgo 会话目录 / 单文件，或 UTP v2 JSONL 文件 / 目录
agenteval ingest /path/to/sessions

# 查看所有轨迹
agenteval ls

# 删除一条或多条轨迹（级联清理 Span、FTS 索引、评分与标注）
agenteval rm <trajectory_id> [<trajectory_id_2> ...]
```

导入或上传 Virgo 会话文件夹时，请保留 `session.jsonl` 与 `requests/`、`responses/`、`subagents/` 的相对位置。AgentEval 从请求正文读取系统提示、工具定义和实际发送的消息，并将每份子代理会话导入为独立轨迹。主轨迹中对应的 `agent` 调用可通过 `child_trajectory_id` 定位子轨迹。仅有旧版日志时，导入器从对话记录重建消息历史。

## 3. 对比、检视、检索与标注（CLI）

每条轨迹与步骤采用单层 URI 寻址：

- 轨迹：`eval://<trajectory_id>`
- 轮次：`eval://<trajectory_id>/turn/<turn_idx>`
- 步骤：`eval://<trajectory_id>/turn/<turn_idx>/span/<span_id>`

```bash
# 对比任意两条轨迹的指标与错误差异
agenteval diff <left_id> <right_id>

# 紧凑分诊卡（动作拓扑、死循环、最慢调用、上下文突增）
agenteval triage --failures --limit 20

# 按 URI 或轨迹 ID 精确检视字段并分页续读大字段
agenteval inspect eval://<trajectory_id> --select tool_io
agenteval inspect eval://<trajectory_id>/turn/1/span/<span_id> --select system_prompt --diff-prompt

# 全库或单轨迹全文检索（SQLite FTS5）
agenteval search -q "MissingPolicy"
agenteval search -q "MissingPolicy" --trajectory <trajectory_id>

# 标注与归因证据包
agenteval annotate add --trajectory <trajectory_id> --span-uri <uri> --tag tool-error --note "说明"
agenteval annotate list --trajectory <trajectory_id>
agenteval attribution-pack <annotation_id>

# 导出 Badcase 回归用例
agenteval export-badcases --trajectory <trajectory_id> --format yaml --out badcases.yaml
```

## 4. LLM Judge 与透明抓包代理

```bash
# 使用证据绑定 Rubric 对轨迹打分
agenteval judge <trajectory_id> --rubric rubric.yaml

# 启动透明 HTTP/SSE 代理并将 LLM Span 写入本地账本
agenteval proxy --upstream https://api.openai.com --default-trajectory-id my-session
```

## 5. 开发与测试

```bash
# 后端测试与代码检查
uv run pytest
uv run ruff check .

# 重新安装全局可编辑 CLI
uv tool install --editable --force .

# 前端开发与构建（输出到 src/agenteval/ui/static/）
cd web
npm install
npm run build
```
