# AgentEval 评测与归因使用指南

本文档涵盖快速开始、Manifest 批量评测、评分器与 LLM Judge、L0–L3 渐进式分析归因、Badcase 回归闭环、Web Workbench 以及开发测试方式。

> 安装与非侵入式接入现有 Agent 的详细步骤，请先参见 [docs/onboarding.md](onboarding.md)。

---

## 目录

- [1. 快速开始（5 分钟跑通完整闭环）](#1-快速开始5-分钟跑通完整闭环)
- [2. 编写 Manifest 并批量评测（`agenteval run`）](#2-编写-manifest-并批量评测agenteval-run)
- [3. 评分器与证据绑定裁判（`graders` & `agenteval judge`）](#3-评分器与证据绑定裁判graders--agenteval-judge)
- [4. 渐进式分析、对比与归因（L0–L3 CLI）](#4-渐进式分析对比与归因l0l3-cli)
- [5. 导出 Badcase 形成回归闭环](#5-导出-badcase-形成回归闭环)
- [6. 使用本地 Web 工作台（`agenteval ui`）](#6-使用本地-web-工作台agenteval-ui)
- [7. CLI 命令速查表](#7-cli-命令速查表)
- [8. 开发与测试](#8-开发与测试)

---

## 1. 快速开始（5 分钟跑通完整闭环）

下面的最小示例无需任何外部 API Key，可在本地跑通「运行评测 → 自动打分 → 统计与轨迹排障 → 打开 Web 工作台」。

### 第 1 步：准备一个最小 Python Agent (`demo_agent.py`)

```python
def run_agent(ctx):
    order_id = ctx.input_payload["order_id"]

    # 记录一次模拟的 LLM 调用 span（真实场景也可由 agenteval proxy 自动捕获）
    ctx.emit_span(
        "llm_call",
        {
            "model": "demo-model",
            "system_prompt": "You are a refund assistant.",
            "messages": [{"role": "user", "content": f"Check order {order_id}"}],
            "response_message": {"role": "assistant", "content": "Calling lookup_order"},
            "http_status": 200,
            "response_received": True,
            "input_tokens": 120,
            "output_tokens": 30,
        },
        duration_ms=42.0,
    )

    # 使用 ctx.call_tool 自动记录 tool_call 的入参、返回值、耗时与异常状态
    def lookup_order(order_id: int):
        if order_id == 404:
            raise ValueError("Order not found")
        return {"order_id": order_id, "status": "approved"}

    try:
        info = ctx.call_tool(lookup_order, {"order_id": order_id})
        return f"Order {info['order_id']} is {info['status']}."
    except ValueError:
        return "Order lookup failed."
```

### 第 2 步：编写评测清单 (`eval.yaml`)

```yaml
run_id: demo-v1
sut_name: demo-refund-agent
sut_version: "0.1.0"

target:
  type: python
  entrypoint: demo_agent.py:run_agent

tasks:
  - task_id: refund-ok
    input_payload:
      order_id: 101
  - task_id: refund-missing
    input_payload:
      order_id: 404

graders:
  - type: regex_match
    pattern: "approved"
  - type: required_tools
    tools: [lookup_order]
    require_no_error: true
```

### 第 3 步：运行评测

```bash
agenteval run eval.yaml
# 输出示例：
# demo-v1 | executed=2 skipped=0 | FAIL=1 PASS=1
```

### 第 4 步：从全局到单步快速排障（CLI）

```bash
# L0：查看通过率（含 95% Wilson 置信区间）、分位耗时/Token 与高频错误
agenteval summary demo-v1

# L1：查看失败样本的紧凑分诊卡（动作拓扑、死循环、最慢调用、错误锚点）
agenteval triage demo-v1 --failures

# L2：按 eval:// URI 精确查看失败样本的工具入参、报错与 traceback
agenteval inspect eval://demo-v1/refund-missing --select tool_io
```

### 第 5 步：打开本地 Web 工作台

```bash
agenteval ui --open
# 默认监听 http://127.0.0.1:8765
```

---

## 2. 编写 Manifest 并批量评测（`agenteval run`）

```bash
agenteval run manifest.yaml \
  --store-dir .agenteval \
  --run-id my-run-01 \
  --concurrency 4 \
  --resume
```

- Manifest 支持 **YAML**（`.yaml` / `.yml`）或 **JSON**（`.json`）。
- 每条 Trial 执行完立即增量检查点落盘；超时会强杀整个子进程组并保留已写入的部分轨迹（标记 `partial=true`）。
- 开启 `--resume`（或在 `execution.resume: true` 中设置）时，自动跳过已完整结束且结果为 `PASS` / `FAIL` / `TIMEOUT` 的 Trial，仅重跑 `partial=true`、`ERROR`、`UNSCORED` 或新增的 Task。

### 2.1 三种目标类型（`target.type`）

`target` 支持扁平写法，也支持按类型嵌套（如 `target: {type: python, python: {entrypoint: ...}}`）。

#### ① `python` 目标

```yaml
target:
  type: python
  entrypoint: path/to/agent.py:run_agent   # 支持相对路径 file.py:fn 或可 import 的 module.path:fn
  env:
    MY_FLAG: "1"
```

- 每个 Trial 在独立子进程中运行，支持同步或 `async` 函数。
- **单轮模式**（未配置 `user_sim`）：函数签名为 `fn(ctx)`。
- **多轮模式**（配置了 `user_sim`）：函数签名为 `fn(message, ctx)`，按轮次依次调用。
- `ctx`（`TrialContext`）提供属性与方法：
  - 属性：`run_id`、`trial_id`、`task_id`、`input_payload`、`pre_step_snapshot`、`workdir`、`trace_out`、`conversation`、`turn_idx`
  - `ctx.emit_span(span_type, payload, **fields)`：向当前 Trial 写入一条 UTP Span
  - `ctx.call_tool(tool_fn, arguments_dict, *, tool_name=None, parent_span_id=None)`：包装同步或异步工具调用，自动记录 `tool_call` Span（含耗时、入参、结果、异常类型与 Traceback）

#### ② `cli` 目标

```yaml
target:
  type: cli
  command: ["python", "eval_adapter/run_one.py"]   # 支持参数列表或命令行字符串
  env:
    LOG_LEVEL: info
  use_proxy: true                                  # 可选：为每个 Trial 自动拉起独立临时代理
  proxy_upstream: https://api.openai.com           # use_proxy=true 时必填
  proxy_provider: auto                             # auto | openai | anthropic
```

Runner 自动向子进程注入环境变量：

- `AGENTEVAL_RUN_ID`、`AGENTEVAL_TRIAL_ID`、`AGENTEVAL_TASK_ID`、`AGENTEVAL_WORKDIR`、`AGENTEVAL_TRACE_OUT`
- `AGENTEVAL_TASK_JSON`（包含 `task_id`、`input_payload`、`pre_step_snapshot`）
- `AGENTEVAL_USER_MESSAGE`（当前轮用户输入 JSON）
- 当 `use_proxy: true` 时，自动额外注入 `OPENAI_BASE_URL` 与 `ANTHROPIC_BASE_URL`

输出提取规则：若脚本向 `AGENTEVAL_TRACE_OUT` 写入了当前 Trial 的 `trial_end` 记录，优先使用其 `final_output`（且 `outcome` 为 `ERROR`/`TIMEOUT` 或 `partial=true` 会中止会话）；否则读取进程 stdout（合法 JSON 自动反序列化，否则按字符串处理）。

#### ③ `http` 目标

```yaml
target:
  type: http
  url: http://127.0.0.1:8000/chat
  method: POST                   # 默认 POST
  headers:
    Authorization: "Bearer ..."
  message_field: message         # 请求体中的消息字段名，默认 message
  session_id_field: session_id   # 请求/响应体中的会话 ID 字段名，默认 session_id
  response_field: response       # 响应体中的回复字段名，默认 response
  timeout_seconds: 60            # 单次请求超时，默认 60
```

自动透传 `X-AgentEval-Run-Id`、`X-AgentEval-Trial-Id`、`X-AgentEval-Turn-Idx` 请求头，并跨轮延续服务端返回的 `session_id` 字段或 `x-session-id` 响应头。

### 2.2 任务列表（`tasks`）与执行控制（`execution`）

```yaml
tasks:
  - task_id: refund-001
    trial_id: refund-001         # 可选，须匹配 [A-Za-z0-9._-]+；默认取 source_trial_id 或 task_id
    input_payload:
      message: "帮我退掉订单 #101"
    user_sim:                    # 可选：仅覆盖当前 Task 的用户模拟器配置
      turns: ["我要退单", "订单号是 101"]

# tasks 也可以直接指向外部文件（相对 manifest 所在目录，支持 .json / .jsonl / .yaml）：
# tasks: badcases.yaml           # 直接消费 `agenteval export-badcases` 导出的文件

execution:
  concurrency: 4                 # 最大并发 Trial 数，默认 4
  timeout_seconds: 120           # 单条 Trial 总超时（含执行与评分），默认 120
  max_turns: 10                  # 多轮对话上限，默认 10
  isolated_workspace: false      # true 时为每个 Trial 分配独立临时工作目录并自动清理
  resume: false                  # 是否启用断点续跑，默认 false
```

### 2.3 多轮用户模拟器（`user_sim`）

支持两种模式，可在 Manifest 顶层配置，也可在单个 `task` 内按字段覆盖。模拟器的交互记录在 `user_sim` Span 中，其 Token 单独记为 `sim_tokens`，**不计入被测 Agent 的 Token 统计**。

**脚本模式（`mode: scripted`，零模型开销）**：

```yaml
user_sim:
  mode: scripted
  turns:
    - "我想查一下退款进度"
    - "订单号是 101"
  stop_on_substring: "已批准"    # 命中即提前结束对话
  max_turns: 6
```

**LLM 驱动模式（`mode: llm`）**：

```yaml
user_sim:
  mode: llm
  provider: openai               # openai | anthropic
  model: gpt-4o-mini
  # base_url: https://your-gateway.example.com/v1
  # api_key_env: MY_OPENAI_KEY
  persona: "着急退款的普通消费者，不会主动一次性说全信息"
  goal: "完成订单 101 的退款申请"
  constraints:
    - "只有在客服询问订单号时才给出 101"
  termination_criteria: "客服明确确认退款已提交或明确拒绝并说明原因时结束"
  max_turns: 6
  timeout_seconds: 30
```

---

## 3. 评分器与证据绑定裁判（`graders` & `agenteval judge`）

在 Manifest 中配置 `graders` 时，一条 Trial **所有评分器均返回 `passed: true` 才记为 `PASS`**，任一返回 `passed: false` 记为 `FAIL`，否则保持 `UNSCORED`。

### 3.1 七种确定性评分器

```yaml
graders:
  # 1. 精确匹配（支持点分路径访问 JSON 字段与数组下标）
  - type: exact_match
    expected: "approved"
    field_path: "result.status"  # 可选，例如 answer.0
    strip: true                  # 默认 true
    case_insensitive: true       # 默认 false

  # 2. 正则匹配（支持取反）
  - type: regex_match
    pattern: "Order \\d+ is approved"
    case_insensitive: false
    negate: false                # true 表示禁止匹配

  # 3. JSON Schema 校验（Draft 2020-12，可校验最终输出或工具入参/出参）
  - type: json_schema
    target: tool_arguments       # final_output (默认) | tool_arguments | tool_result
    tool_name: lookup_order      # target 为 tool_* 时必填
    schema:
      type: object
      required: [order_id]
      properties:
        order_id: { type: integer }

  # 4. 关键事实覆盖率（同时统计 recall 与 forbidden_facts 的 precision）
  - type: fact_coverage
    expected_facts: ["订单 101", "退款已提交"]
    forbidden_facts: ["内部错误"]
    use_regex: false             # 默认 false
    min_recall: 1.0              # 默认 1.0
    min_precision: 1.0           # 默认 1.0

  # 5. 必调工具与顺序校验
  - type: required_tools
    tools: [lookup_order, submit_refund]
    in_order: true               # 默认 false（为 false 时校验调用次数满足多重集包含）
    require_no_error: true       # 默认 true

  # 6. 引用真实性校验（核验最终输出中的 URL 和 [citation] 是否真实出现在 retrieval span 中）
  - type: citation_validity
    min_citations: 1             # 默认 1
    min_precision: 1.0           # 默认 1.0
    # citation_pattern: "\\(ref:([^)]+)\\)"   # 可选自定义正则

  # 7. 自定义 Python 评分器（在独立子进程执行，受 Trial 超时保护）
  - type: custom_python
    name: custom_policy_check
    entrypoint: eval_checks.py:check_refund
```

自定义 Python 评分器函数接收 `ctx: GraderContext`（支持同步或 `async`），可访问 `ctx.final_output`、`ctx.trial`、`ctx.spans`、`ctx.payload(span)`、`ctx.task`，返回 `bool`、含 `"passed"` 的 `dict`（可选附带 `score`、`rationale`、`dimensions`、`evidence_span_uris`）或 `GradeRecord`。

### 3.2 证据绑定 LLM Judge（`type: llm_judge` 与 `agenteval judge`）

LLM Judge 采用 **Fail-closed 证据绑定机制**：

- 任何**未通过维度**、**扣分维度（`score < max_score`）**以及**整体 `FAIL`**，都必须给出当前 Trial 中真实存在的 `eval://...` Span URI 作为证据。
- 若裁判模型编造 URI、引用其他 Trial 的 URI、或遗漏必填维度，框架会自动携带具体校验错误重试（`max_retries` 次）；仍未通过则拒绝对该 Trial 给出通过/失败结论，记为 `UNSCORED` 并记录 `evidence_validation_errors`。
- Judge 自身开销独立记在 `judge_accounting` 中，不会混入被测 Agent 指标。

编写 Rubric 配置文件（例如 `rubric.yaml`）：

```yaml
name: refund-policy-judge
provider: openai                 # openai | anthropic
model: gpt-4o-mini
# base_url: https://your-gateway.example.com/v1
# api_key_env: JUDGE_API_KEY
temperature: 0.0
max_retries: 1
pass_score: 4.0                  # 可选：总分及格线
instructions: "仅根据观测到的工具返回与消息历史判断，不得脑补未记录的事实。"
dimensions:
  - name: policy_compliance
    description: "是否先查询订单状态再决定退款，未违反退款规则"
    max_score: 5.0
    pass_threshold: 4.0
    weight: 1.0
  - name: response_clarity
    description: "回复结论清晰、无幻觉"
    max_score: 5.0
    pass_threshold: 3.0
    weight: 1.0
```

两种使用方式：

1. **写入 Manifest 自动随跑随评**：
   ```yaml
   graders:
     - type: llm_judge
       rubric: rubric.yaml       # 可指向外部 YAML/JSON，也可直接内联 Rubric 字段
   ```
2. **对已落盘的 Run 独立事后评判（可反复迭代 Rubric 而不重跑 Agent）**：
   ```bash
   # 默认对 run 内所有非 partial 的 trial 打分
   agenteval judge demo-v1 --rubric rubric.yaml

   # 仅对指定 trial 打分（可显式包含 partial trial）并输出 JSON
   agenteval judge demo-v1 --rubric rubric.yaml --trial refund-missing --json
   ```

---

## 4. 渐进式分析、对比与归因（L0–L3 CLI）

AgentEval 的分析 CLI 遵循 **L0 → L3 渐进式信息披露**，避免一次性打印几十万字符轨迹撑爆终端或 LLM 上下文。**所有分析命令均支持 `--store-dir` 与 `--json`。**

### L0：全局统计与跨 Run 回归对比

```bash
# 查看单次 Run 的诚实统计（剔除 infra ERROR/UNSCORED 后的通过率 + 95% Wilson CI，
# 以及耗时/Token/成本分位数与观测覆盖率；缺失指标保持 null 不补零）
agenteval summary demo-v1 --top-errors 8

# 对比基线与候选 Run（按 task_id 唯一配对且强校验 task_digest 一致，
# 输出 Fixed / Regressed / Still Failing / Still Passing 及配对 Bootstrap 95% CI）
agenteval diff demo-v1 demo-v2 --resamples 2000 --seed 42
```

### L1：紧凑轨迹分诊卡（不读取大 Blob）

```bash
# 只看失败/异常/部分轨迹的紧凑分诊卡
agenteval triage demo-v1 --failures --limit 20

# 按状态过滤或排除 partial trial
agenteval triage demo-v1 --outcome TIMEOUT --exclude-partial
```

每张分诊卡自动提炼：动作拓扑（`T0:llm->tool:lookup[ERR]`）、死循环/重复参数/重复错误签名（`spin_loops`）、上下文暴涨点（`context_jumps`）、最慢 LLM/Tool 的 URI 锚点、Judge 扣分与已有标注。

### L2：精确寻址检视与全文检索

每条轨迹与步骤均有稳定的 `eval://` URI：

- Trial：`eval://<run_id>/<trial_id>`
- Turn：`eval://<run_id>/<trial_id>/turn/<turn_idx>`
- Span：`eval://<run_id>/<trial_id>/turn/<turn_idx>/span/<span_id>`

```bash
# 按字段组精确检视，避免拉取无关大字段
agenteval inspect eval://demo-v1/refund-missing --select tool_io
agenteval inspect eval://demo-v1/refund-missing --turns 0:2 --select messages,response,network
agenteval inspect eval://demo-v1/refund-missing/turn/1/span/<span_id> --select system_prompt --diff-prompt

# 当输出提示 TRUNCATED 时，按提示的字符偏移量续读
agenteval inspect eval://demo-v1/refund-missing/turn/0/span/<span_id> --select messages --offset 4000 --limit 4000
```

`--select` 可选字段组（逗号分隔或重复传入）：
`system_prompt`、`tools_schema`、`messages`、`response`、`network`、`tool_io`、`retrieval`、`subagent`、`user_sim`、`guardrail`、`judge`。

全文检索（SQLite FTS5）：

```bash
agenteval search demo-v1 -q "Order not found" --span-type TOOL_CALL --limit 20
# --span-type 可选值：LLM_CALL | TOOL_CALL | RETRIEVAL | SUBAGENT | USER_SIM | GUARDRAIL
# 如需使用原生 FTS5 查询语法，追加 --raw-fts
```

### L3：人工/自动标注与归因证据包

```bash
# 添加锚定到具体 span 或字段的标注（返回 annotation_id）
agenteval annotate add \
  --run demo-v1 \
  --trial refund-missing \
  --span-uri eval://demo-v1/refund-missing/turn/0/span/<span_id> \
  --tag tool-error --tag refund \
  --note "404 订单未兜底提示用户核对单号" \
  --author alice

# 查看或删除标注
agenteval annotate list --run demo-v1 --tag tool-error
agenteval annotate delete <annotation_id>

# 一键打包归因证据（汇总标注、目标 span 原始载荷、生效 System Prompt、
# 相对上一轮的 Prompt Diff、涉及工具 Schema、因果拓扑与下钻命令）
agenteval attribution-pack <annotation_id> --max-chars 16000
# 或按标签批量打包（最多 --limit 条）
agenteval attribution-pack --tag tool-error --run demo-v1 --limit 5
```

---

## 5. 导出 Badcase 形成回归闭环

```bash
# 默认导出指定 Run 中 outcome 为 FAIL / TIMEOUT 的样本
agenteval export-badcases demo-v1 --format yaml --out regression_cases.yaml

# 按标注标签或指定 trial 导出（支持 json / jsonl / yaml）
agenteval export-badcases demo-v1 --tag tool-error --format jsonl --out tagged_cases.jsonl
agenteval export-badcases demo-v1 --trial refund-missing --out single_case.json
```

导出的每条 Case 自动保留：

- 原始 `task_id`、`task_digest`、`input_payload`（确保回归后能在 `agenteval diff` 中与历史 Run 精确配对）
- `pre_step_snapshot`：故障前最近一次 LLM 调用的完整 `system_prompt` 与 `messages` 快照
- `failure_context`（错误签名、死循环、标注、Judge 扣分）与 `suggested_checks`

将 `tasks: regression_cases.yaml` 填入新 Manifest 即可完成回归验证：

```bash
agenteval run regression_manifest.yaml --run-id demo-v2
agenteval diff demo-v1 demo-v2
```

---

## 6. 使用本地 Web 工作台（`agenteval ui`）

```bash
agenteval ui --store-dir .agenteval --host 127.0.0.1 --port 8765 --open
```

Web Workbench 支持顶部栏一键切换**中文 / EN**（自动识别浏览器语言并记住偏好），支持在界面内直接导入轨迹（点击顶部栏或空账本页的「导入轨迹」，支持拖拽/选择 UTP JSONL 文件或目录、Virgo 会话/工作区目录上传，或填写本地路径直接读取，并支持自动格式识别、Run ID 覆盖与自定义脱敏规则），内置三大核心视图：

1. **Run Dashboard**：展示 Run 通过率与 Wilson 95% 置信区间、耗时/Token/成本分位数与覆盖率、高频错误签名，支持按 Outcome、Partial 状态、Rubric 维度与分数区间、工具错误签名、耗时、缓存命中率、标注/标签及全文搜索多维筛选与排序。
2. **Side-by-Side Diff**：选择基线与候选 Run，直观查看 Fixed / Regressed / Still Failing / Still Passing 任务分类及配对 Bootstrap 95% CI，点击任意任务进入双栏轨迹对比。
3. **Trajectory Reader**：
   - **Waterfall Timeline & 快速跳转**：一键跳转到最慢 LLM、最慢 Tool、Spin Loop 与 Context Jump。
   - **四维 Span 检视器**：`System Prompt`（Markdown 渲染 / 源码 / Turn Diff）、`Messages`（消息历史、Thinking/Reasoning、Tool Calls，支持划选正文直接添加标注）、`Tool Use`（入参、出参、完整 Traceback 与 Tool Schema）、`Network & Usage`（HTTP 状态、TTFT、生成耗时、Token 与缓存命中拆解），大字段支持增量分页加载。
   - **Judge 评分与人工校准**：点击证据 URI 直达对应 Span；可针对单维度或总分提交人工校准（Calibration），并在顶部栏一键导出 `calibrations.jsonl`。
   - **标注管理与 Badcase 导出**：查看/复制 `agenteval attribution-pack` 命令，或在弹窗中选择截止轮次直接导出 Badcase 文件。

---

## 7. CLI 命令速查表

| 命令 | 用途 |
| --- | --- |
| `agenteval onboarding show-skill` | 打印非侵入式外部接入规范（适合人类与 Coding Agent） |
| `agenteval onboarding init --template {A\|B\|C} --out <dir>` | 拷贝代理 / Python 包装器 / HTTP 黑盒适配器模板 |
| `agenteval proxy --upstream <url> ...` | 启动透明 SSE 反向代理，抓包并脱敏记录 `llm_call` |
| `agenteval verify-adapter ...` | 四道门禁验收外部适配器或离线 UTP 轨迹 |
| `agenteval ingest <path> ...` | 将 UTP JSONL 或 Virgo 会话目录导入本地账本（自动脱敏与建索引） |
| `agenteval run <manifest> ...` | 执行 YAML/JSON 评测清单（支持并发、隔离目录、多轮模拟、断点续跑） |
| `agenteval judge <run_id> --rubric <file> ...` | 使用证据绑定 LLM Judge 对已落盘 Trial 评分 |
| `agenteval summary <run_id>` | L0：查看通过率、置信区间、分位指标、Judge 开销与高频错误 |
| `agenteval diff <base> <cand>` | L0：跨 Run 任务配对回归对比与配对 Bootstrap 置信区间 |
| `agenteval triage <run_id>` | L1：输出紧凑分诊卡（拓扑、死循环、上下文暴涨、最慢锚点） |
| `agenteval inspect <target>` | L2：按 `eval://` URI 精确投影字段并支持大字段偏移分页 |
| `agenteval search <run_id> -q <query>` | L2：基于 SQLite FTS5 全文检索 Span 文本 |
| `agenteval annotate {add\|list\|delete}` | L3：管理锚定到 Trial / Turn / Span / 字段的标注 |
| `agenteval attribution-pack ...` | L3：按标注 ID 或标签一键组装归因证据包 |
| `agenteval export-badcases <run_id> ...` | 导出含故障前对话快照的 Badcase 回归用例 |
| `agenteval ui` | 启动本地 FastAPI + React Web 评测工作台 |

---

## 8. 开发与测试

### 运行后端测试与代码检查

```bash
uv run pytest
uv run ruff check .
```

### 前端工作台开发与重新打包（仅修改 `web/` 时需要）

```bash
cd web
npm install

# 终端 1：启动后端 API（默认 8765）
uv run agenteval ui --port 8765

# 终端 2：启动 Vite 热重载开发服务器（默认 5173，自动将 /api 代理到 8765）
npm run dev

# 类型检查并重新构建静态资源到 src/agenteval/ui/static/
npm run build
```
