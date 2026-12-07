# AgentEval 使用指南

AgentEval 以**单条轨迹（Trajectory）**为核心寻址单位，并支持可选的**轻量分组（Group）**属性用于归类评测批次（如 `virgo-50/baseline-v1`）。普通导入默认保持未分组，不会把同一工作目录下的 Virgo 会话自动合并为一组；组仅用于列表筛选、批量管理与对比页快捷定位，不限制跨组任意对比。默认账本固定在 `~/.agenteval`（不受终端当前目录影响，可用 `--store-dir` 或 `AGENTEVAL_STORE_DIR` 覆盖）。

## 1. 一键启动工作台

```bash
# 终端任意目录下直接启动并打开浏览器
agenteval

# 自定义端口或不自动打开浏览器
agenteval --port 8765 --no-open
```

Web 工作台包含三大核心视图：

1. **轨迹列表（Trajectories）**：顶部提供分组切换条（全部分组 / 未分组 / 各分组计数与 PASS 摘要），默认折叠关联子代理轨迹并支持按需展开；支持全文与 ID/标题检索、多维筛选排序、拖放/本地路径导入（可选分组名）、批量归组/重命名/删除整组，以及勾选任意 2 条轨迹一键进入对比。
2. **单轨迹阅读器（Trajectory Reader）**：支持「轨迹流 / 对话视图」切换、快速跳转（最慢 LLM / 最慢工具 / 死循环 / 上下文突增）、System Prompt / Messages / Tool Use / Network 四维检视、LLM Judge 评分校准、标注管理与 Badcase 导出，并可一键发起对比。
3. **双栏轨迹对比（Compare）**：左右两侧各自提供独立的「分组筛选 + 轨迹选择器」，既可组内对比也可自由跨组对比，并支持右侧「匹配同题」一键定位；顶部展示关键指标与差值，下方双栏各自独立滚动展示轨迹流或对话视图，点击任意步骤可在右侧就地展开详情检视器与标注。

## 2. 轨迹导入与分组管理

```bash
# 导入 Virgo 会话目录 / 单文件，或 UTP v2 JSONL 文件 / 目录（默认未分组）
agenteval ingest /path/to/sessions

# 导入并显式指定分组
agenteval ingest /path/to/traces --group virgo-50/exp-1

# 查看所有轨迹或按分组筛选
agenteval ls
agenteval ls --group virgo-50/baseline-v1
agenteval ls --ungrouped

# 分组管理（查看分组、批量归组、移出分组、重命名、整组删除）
agenteval groups
agenteval group assign virgo-50/exp-1 <traj_id_1> <traj_id_2>
agenteval group clear <traj_id_1>
agenteval group rename virgo-50/exp-1 virgo-50/exp-final
agenteval group rm virgo-50/exp-final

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
